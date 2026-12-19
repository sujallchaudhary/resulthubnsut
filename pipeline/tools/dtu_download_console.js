/*
 * DTU result PDF downloader for ResultHub — paste into the DevTools console ON
 * https://exam.dtu.ac.in/result.htm after the page has loaded normally in your browser.
 *
 * A green button appears at the top-right of the page. Click it and choose the folder
 *   resulthubnsut/pipeline/data/inbox/dtu
 * (Chrome/Edge will ask to allow editing that folder — allow). PDFs are then written straight
 * into that folder, one at a time with a pause between files. Files already in the folder are
 * skipped, so you can re-run any time to resume.
 *
 * It stops by itself if the site returns anything other than a PDF (e.g. a verification page):
 * reload the page, pass the check, paste again, click the button again.
 *
 * Groups: 1 = parser samples, 2 = Even-2026 regular (sem 2/4/6/8), 3 = Odd-2025 sem 3 & 5,
 *         4 = Odd-2025 sem 1 & 7, 5 = reappear / revised.
 */
(() => {
  const GROUPS = [1, 2, 3, 4, 5];   // edit to download only some groups, e.g. [1, 2]
  const DELAY_MS = 2500;            // pause between downloads — please keep it polite

  if (location.hostname !== 'exam.dtu.ac.in') {
    console.error('Run this on https://exam.dtu.ac.in/result.htm (same site), not on another page.');
    return;
  }
  if (!window.showDirectoryPicker) {
    console.error('This browser has no folder access API — use Chrome or Edge.');
    return;
  }

  const FILES = [{"path": "/result_2026/E26_BTECH_II_CS_1970.pdf","group": 1},{"path": "/result_2026/E26_REV_BTECH_EC_II_1985.pdf","group": 1},{"path": "/result_2026/E26_RE_BTECH_BT_4_1966.pdf","group": 1},{"path": "/result_2026/E26_BTECH_AE_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_BT_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_CE_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_CH_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_CO_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_EC_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_EE_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_EN_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_EP_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_AE_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_BT_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_CE_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_CH_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_CY_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_DA_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_EC_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_EE_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_EN_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_EP_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_IT_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_MC_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_ME_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_PE_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_SE_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_II_VL_1970.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IT_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_AE_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_BT_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_CE_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_CH_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_CS_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_EC_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_EE_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_EN_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_EP_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_IT_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_MC_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_ME_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_PE_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_IV_SE_1963.pdf","group": 2},{"path": "/result_2026/E26_BTECH_MC_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_ME_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_PE_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_SE_VIII_1950.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_AE_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_BT_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_CE_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_CH_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_CS_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_EC_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_EE_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_EN_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_EP_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_IT_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_MC_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_ME_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_PE_1957.pdf","group": 2},{"path": "/result_2026/E26_BTECH_VI_SE_1957.pdf","group": 2},{"path": "/result_2026/O25_BTECH_AE_R2_V_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_BT_V_R1_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_CE_V_R1_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_CH_V_R1_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_CS_V_R4_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_EC_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_EE_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_EN_V_R1_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_EP_V_R1_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_BT_R2_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_CS_1944.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_CS_R7_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_EE_R3_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_EP_R3_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_MC_R3_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R1_CH_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R1_EN_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R1_IT_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R2_AE_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R2_EC_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R4_PE_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R4_SE_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R5_CE_1932.pdf","group": 3},{"path": "/result_2026/O25_BTECH_III_R5_ME_1943.pdf","group": 3},{"path": "/result_2026/O25_BTECH_IT_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_MC_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_ME_V_R3_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_PE_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_SE_V_R2_1936.pdf","group": 3},{"path": "/result_2026/O25_BTECH_II_EE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_IV_EE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_AE_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_BT_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_CE_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_CH_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_CS_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_CY_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_DA_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_EC_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_EE_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_EN_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_EP_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_IT_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_ME_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_PE_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_SE_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_I_VL_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_MC_R2_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_BT_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_CE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_CH_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_EE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_EN_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_EP_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_IT_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_MC_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R3_PE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R4_AE_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R4_CO_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R4_EC_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R4_ME_1932.pdf","group": 4},{"path": "/result_2026/O25_BTECH_VII_R4_SE_1932.pdf","group": 4},{"path": "/result_2026/E26_REV_BTECH_EE_II_1986.pdf","group": 5},{"path": "/result_2026/E26_REV_BTECH_EE_IV_1986.pdf","group": 5},{"path": "/result_2026/E26_REV_BTECH_VIII_1973.pdf","group": 5},{"path": "/result_2026/E26_REV_BTECH_VI_1973.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_CE_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_CH_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_CO_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_EC_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_EE_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_EN_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_EP_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_BT_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_CE_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_CO_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_EC_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_EE_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_EN_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_IT_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_MC_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_ME_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_II_PE_1970.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_IT_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_MC_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_ME_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_SE_4_1966.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_AE_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_BT_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_CE_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_CH_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_CO_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_EC_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_EE_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_EN_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_EP_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_IT_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_MC_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_ME_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_PE_1957.pdf","group": 5},{"path": "/result_2026/E26_RE_BTECH_VI_SE_1957.pdf","group": 5},{"path": "/result_2026/O25_REV_BTECH_ME_I_1985.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_AE_V_R1_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_BT_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_CE_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_CH_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_CO_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_EC_V_R1_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_EE_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_EN_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_EP_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_AE_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_CH_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_CO_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_EC_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_EE_R1_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_EN_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_EP_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_IT_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_MC_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_ME_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_PE_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_III_R1_CE_1932.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_IT_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_MC_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_ME_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_PE_V_1936.pdf","group": 5},{"path": "/result_2026/O25_RE_BTECH_SE_V_1936.pdf","group": 5}];
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  document.getElementById('resulthub-dl')?.remove();
  const btn = Object.assign(document.createElement('button'), {
    id: 'resulthub-dl',
    textContent: 'ResultHub: choose inbox folder & download',
  });
  Object.assign(btn.style, {
    position: 'fixed', top: '12px', right: '12px', zIndex: 2147483647, padding: '10px 14px',
    background: '#16a34a', color: '#fff', border: 0, borderRadius: '8px', font: '600 14px system-ui',
    cursor: 'pointer', boxShadow: '0 2px 8px rgba(0,0,0,.3)',
  });
  document.body.appendChild(btn);
  const status = (t) => { btn.textContent = t; console.log('ResultHub:', t); };

  btn.onclick = async () => {
    let dir;
    try {
      dir = await window.showDirectoryPicker({ id: 'resulthub-dtu-inbox', mode: 'readwrite' });
    } catch (e) {
      return status('Folder not chosen — click to try again');
    }
    btn.disabled = true;

    const existing = new Set();
    for await (const [name] of dir.entries()) existing.add(name);
    const todo = FILES.filter((f) => GROUPS.includes(f.group) && !existing.has(f.path.split('/').pop()));
    status(`${todo.length} to download (${FILES.length - todo.length} already in folder)`);

    let ok = 0;
    for (const [i, f] of todo.entries()) {
      const name = f.path.split('/').pop();
      try {
        const res = await fetch(f.path, { credentials: 'same-origin' });
        const type = res.headers.get('content-type') || '';
        if (!res.ok || !type.includes('pdf')) {
          status(`Stopped at ${name} (HTTP ${res.status}). Reload, pass the check, paste again.`);
          console.warn(`Got ${type} instead of a PDF for ${name}`);
          btn.disabled = false;
          return;
        }
        const blob = await res.blob();
        const handle = await dir.getFileHandle(name, { create: true });
        const w = await handle.createWritable();
        await w.write(blob);
        await w.close();
        ok += 1;
        status(`[${i + 1}/${todo.length}] ${name} (${(blob.size / 1024).toFixed(0)} KB)`);
      } catch (e) {
        console.warn(`Failed ${name}: ${e.message} — re-run to retry.`);
      }
      await sleep(DELAY_MS);
    }
    status(`Done — ${ok} saved this run. Click again to re-check.`);
    btn.disabled = false;
  };

  console.log('ResultHub: click the green button (top-right) and pick pipeline/data/inbox/dtu');
})();
