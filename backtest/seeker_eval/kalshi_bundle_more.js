// Kalshi slice bundler for several ticker prefixes, for pmxt's hourly order-book archive
// (https://archive.pmxt.dev, CC BY 4.0). A variant of collectors/pmxt/kalshi_bundle.js, which keeps
// the row groups of one prefix; this one keeps the groups of every prefix in
// `pmxtMore.config.prefixes` and can first say how much that is.
//
// Use it when r2kalshi.pmxt.dev cannot be reached from the terminal but opens in a browser.
// Open any address on https://r2kalshi.pmxt.dev/, paste this file into the console, then:
//
//   await pmxtMore.measure('2026-05-14T14', '2026-05-23T01')    // footers only: how many bytes the groups hold
//   await pmxtMore.prepare('2026-05-14T14', '2026-05-23T01')    // fetch until about `limit` bytes are in memory
//
// prepare() shows a "Save bundle" button. A download needs a click: press it, then call prepare
// again from `pmxtMore.state.next` for the hours that did not fit. The saved files have the same
// layout as kalshi_bundle.js writes; unpack them with
//
//   backtest/seeker_eval/kalshi_extra.py <folder> --pattern 'kalshi_more_*.bin' --prefix ... --out ...
//
// A request that stops receiving bytes, or receives them too slowly, is dropped and asked again
// from the byte it stopped at: without that, one stalled connection holds a whole bundle back for
// ever. Requests bypass the browser's cache (`no-store`), which otherwise keeps a half-written
// range of the same file locked. Timing comes from a worker, because the timers of a page that
// sits in the background fire only once a minute. `pmxtMore.state.current` says what every request
// in flight is doing.
(() => {
  const TAIL = 65536; // the Parquet reader asks for the last 64 KiB first
  const IDLE = 15000; // a request without a new byte for this long is asked again
  const SLOW = 100000; // ... and so is one that averaged less than this many bytes a second over half a minute
  const text = (bytes) => new TextDecoder().decode(bytes);
  const config = {
    prefixes: ['FEDHIKE-', 'KX3MTBILL-', 'KXBALANCESHEET-', 'KXCREDITC-', 'KXDOTPLOT-', 'KXEMERCUTS-', 'KXLARGECUT-', 'KXRATECUT', 'KXUSTYLD-', 'KXZERORATE-'],
  };
  const state = {status: 'idle', retries: 0, current: {}, lastError: null};

  // Just enough of Thrift's compact protocol to read a Parquet footer.
  class ThriftReader {
    constructor(bytes) { this.b = bytes; this.p = 0; }
    byte() { return this.b[this.p++]; }
    varint() { let result = 0, scale = 1; for (;;) { const x = this.b[this.p++]; result += (x & 0x7f) * scale; if (!(x & 0x80)) return result; scale *= 128; } }
    zigzag() { const n = this.varint(); return n % 2 === 0 ? n / 2 : -(n + 1) / 2; }
    binary() { const n = this.varint(); const out = this.b.subarray(this.p, this.p + n); this.p += n; return out; }
    value(type) {
      switch (type) {
        case 1: return true;
        case 2: return false;
        case 3: { const v = this.byte(); return v > 127 ? v - 256 : v; }
        case 4: case 5: case 6: return this.zigzag();
        case 7: { const v = new DataView(this.b.buffer, this.b.byteOffset + this.p, 8).getFloat64(0, true); this.p += 8; return v; }
        case 8: return this.binary();
        case 9: case 10: return this.list();
        case 11: return this.map();
        case 12: return this.struct();
        default: throw new Error('thrift type ' + type + ' at ' + this.p);
      }
    }
    list() { const head = this.byte(); let size = head >> 4; const type = head & 15; if (size === 15) size = this.varint(); const out = new Array(size); for (let i = 0; i < size; i++) out[i] = (type === 1 || type === 2) ? this.byte() === 1 : this.value(type); return out; }
    map() { const size = this.varint(); if (!size) return []; const kv = this.byte(); const out = []; for (let i = 0; i < size; i++) out.push([this.value(kv >> 4), this.value(kv & 15)]); return out; }
    struct() { const out = {}; let last = 0; for (;;) { const head = this.byte(); if (head === 0) return out; const delta = head >> 4, type = head & 15; const id = delta ? last + delta : this.zigzag(); last = id; out[id] = this.value(type); } }
  }

  // Half-second ticks that keep coming while the page is in the background.
  const ticks = (() => {
    const jobs = new Set();
    const run = () => { for (const job of [...jobs]) job(); };
    try {
      const worker = new Worker(URL.createObjectURL(new Blob(['setInterval(() => postMessage(0), 500)'], {type: 'text/javascript'})));
      worker.onmessage = run;
    } catch (error) { /* the page's own timer below still runs, late */ }
    setInterval(run, 5000);
    return {
      every(job) { jobs.add(job); return () => jobs.delete(job); },
      sleep(ms) { const until = Date.now() + ms; return new Promise((resolve) => { const stop = this.every(() => { if (Date.now() >= until) { stop(); resolve(); } }); }); },
    };
  })();

  // One byte range of one file; null when the file does not exist. The body is read piece by
  // piece, so that a connection that went quiet or slow is noticed; the next attempt asks only
  // for what is still missing, and an attempt that brought new bytes does not count as a failure.
  let serial = 0;
  async function get(name, rangeHeader) {
    const id = ++serial;
    const label = name.slice(-21, -8);
    let bytes = null, size = 0, first = null, last = null, total = null, failures = 0;
    try {
      for (;;) {
        const controller = new AbortController();
        const began = Date.now(), sizeBefore = size;
        const header = first === null ? rangeHeader : 'bytes=' + (first + size) + '-' + last;
        const trace = state.current[id] = {name: label, range: header, failures, phase: 'headers', got: size, of: bytes ? bytes.length : null, began};
        let heard = began, fatal = false;
        const stop = ticks.every(() => {
          const now = Date.now();
          if (now - heard > IDLE) { trace.phase = 'aborted: quiet'; controller.abort(); }
          else if (now - began > 30000 && (size - sizeBefore) / ((now - began) / 1000) < SLOW) { trace.phase = 'aborted: slow'; controller.abort(); }
        });
        try {
          const response = await fetch('/' + name, {headers: {Range: header}, signal: controller.signal, cache: 'no-store'});
          if (response.status === 404 && first === null) return null;
          if (response.status !== 206) throw new Error('status ' + response.status);
          const range = /bytes (\d+)-(\d+)\/(\d+)/.exec(response.headers.get('content-range') || '');
          if (!range) throw new Error('no content-range');
          if (first === null) {
            first = Number(range[1]); last = Number(range[2]); total = Number(range[3]);
            bytes = new Uint8Array(last - first + 1);
          } else if (Number(range[1]) !== first + size || Number(range[2]) !== last || Number(range[3]) !== total) {
            fatal = true;
            throw new Error('asked for ' + header + ', got ' + range[0]);
          }
          trace.phase = 'body'; trace.of = bytes.length; heard = Date.now();
          const reader = response.body.getReader();
          for (;;) {
            const {done, value} = await reader.read();
            if (done) break;
            if (size + value.length > bytes.length) { fatal = true; throw new Error('longer than its content-range'); }
            bytes.set(value, size);
            size += value.length;
            trace.got = size; heard = Date.now();
          }
          if (size !== bytes.length) throw new Error(size + ' bytes of ' + bytes.length);
          return {bytes, total};
        } catch (error) {
          state.lastError = label + ' ' + header + ': ' + error;
          failures = size > sizeBefore ? 0 : failures + 1;
          if (fatal || failures > 8) throw new Error(label + ' ' + header + ': ' + error);
          state.retries++;
          await ticks.sleep(Math.min(8000, 1000 * (failures + 1)));
        } finally {
          stop();
        }
      }
    } finally {
      delete state.current[id];
    }
  }

  // The footer of one hourly file, and the byte ranges of the row groups that can hold a wanted prefix.
  const plans = new Map();
  async function plan(hour) {
    if (plans.has(hour)) return plans.get(hour);
    const name = 'kalshi_orderbook_' + hour + '.parquet';
    const end = await get(name, 'bytes=-' + TAIL);
    if (!end) { plans.set(hour, null); return null; }
    const size = end.total;
    let tail = end.bytes;
    const footerLength = new DataView(tail.buffer, tail.byteOffset + tail.length - 8, 4).getUint32(0, true);
    if (footerLength + 8 > tail.length) {
      const more = (await get(name, 'bytes=' + (size - 8 - footerLength) + '-' + (size - tail.length - 1))).bytes;
      const joined = new Uint8Array(more.length + tail.length);
      joined.set(more); joined.set(tail, more.length);
      tail = joined;
    }
    const meta = new ThriftReader(tail.subarray(tail.length - 8 - footerLength, tail.length - 8)).struct();
    const leaves = meta[2].slice(1).filter((element) => !element[5]);
    const ticker = leaves.findIndex((element) => text(element[4]) === 'market_ticker');
    const groups = [];
    for (const [index, group] of meta[4].entries()) {
      const stats = group[1][ticker][3][12];
      const low = text(stats[6] || stats[2]), high = text(stats[5] || stats[1]);
      if (!config.prefixes.some((prefix) => low <= prefix + '\x7f' && high >= prefix)) continue;
      const starts = group[1].map((chunk) => chunk[3][11] !== undefined ? chunk[3][11] : chunk[3][9]);
      const from = Math.min(...starts), to = Math.max(...group[1].map((chunk, i) => starts[i] + chunk[3][7]));
      groups.push({index, from, to, low, high});
    }
    const result = {name, size, tail, groups, all: meta[4].length};
    plans.set(hour, result);
    return result;
  }

  // One hour as a self-describing slice: header (JSON) followed by the byte ranges it lists.
  async function slice(hour) {
    let found = await plan(hour);
    if (!found) return null;
    if (!found.tail) { plans.delete(hour); found = await plan(hour); } // the footer was let go after an earlier slice
    const pieces = [{offset: 0, bytes: new TextEncoder().encode('PAR1')}];
    for (const group of found.groups) pieces.push({offset: group.from, bytes: (await get(found.name, 'bytes=' + group.from + '-' + (group.to - 1))).bytes});
    pieces.push({offset: found.size - found.tail.length, bytes: found.tail});
    const header = new TextEncoder().encode(JSON.stringify({name: found.name, size: found.size, groups: found.groups.map((group) => group.index), pieces: pieces.map((piece) => ({offset: piece.offset, length: piece.bytes.length}))}));
    const length = new Uint8Array(4);
    new DataView(length.buffer).setUint32(0, header.length, true);
    const parts = [new TextEncoder().encode('PQSLICE1'), length, header, ...pieces.map((piece) => piece.bytes)];
    plans.set(hour, {...found, tail: null});
    return {hour, parts, bytes: parts.reduce((sum, part) => sum + part.length, 0)};
  }

  const hoursBetween = (start, end) => {
    const out = [];
    for (let t = Date.parse(start + ':00:00Z'); t <= Date.parse(end + ':00:00Z'); t += 3600000) out.push(new Date(t).toISOString().slice(0, 13));
    return out;
  };

  async function pool(hours, workers, job) {
    let cursor = 0;
    await Promise.all(Array.from({length: workers}, async () => { while (cursor < hours.length) { const index = cursor++; await job(hours[index], index); } }));
  }

  // Footers only: how much the wanted row groups hold.
  async function measure(start, end, workers = 8) {
    const hours = hoursBetween(start, end);
    let bytes = 0, groups = 0, files = 0, whole = 0, missing = 0, largest = 0, all = 0;
    state.measuring = 0;
    await pool(hours, workers, async (hour) => {
      const found = await plan(hour);
      state.measuring++;
      if (!found) { missing++; return; }
      const held = found.groups.reduce((sum, group) => sum + group.to - group.from, 0);
      bytes += held; groups += found.groups.length; files++; whole += found.size; largest = Math.max(largest, held); all += found.all;
    });
    state.measured = {hours: hours.length, files, missing, groups, all, bytes, whole, largest};
    return 'hours ' + hours.length + ' | files ' + files + ' | missing ' + missing + ' | groups wanted ' + groups + ' of ' + all + ' | bytes wanted ' + bytes + ' | bytes of the whole files ' + whole + ' | largest hour ' + largest;
  }

  async function prepare(start, end, limit = 800e6, workers = 6) {
    const hours = hoursBetween(start, end);
    Object.assign(state, {status: 'fetching', slices: [], bytes: 0, missing: [], error: null, saved: false, first: null, last: null, next: null, file: null, hoursDone: 0, inFlight: 0});
    const done = new Map();
    let cursor = 0, stop = false;
    async function worker() {
      while (!stop && cursor < hours.length) {
        const index = cursor++;
        state.inFlight++;
        try { done.set(index, await slice(hours[index])); } catch (error) { state.error = hours[index] + ': ' + error; stop = true; return; } finally { state.inFlight--; }
        let held = 0;
        for (const item of done.values()) held += item ? item.bytes : 0;
        state.bytes = held;
        state.hoursDone = done.size;
        if (held >= limit) stop = true;
      }
    }
    await Promise.all(Array.from({length: workers}, worker));
    if (state.error) { state.status = 'failed'; return describe(); }
    // Keep the unbroken run of hours from the start, so that the next call can resume after it.
    let count = 0;
    while (done.has(count)) count++;
    for (let index = 0; index < count; index++) {
      const item = done.get(index);
      if (item) state.slices.push(item); else state.missing.push(hours[index]);
    }
    state.bytes = state.slices.reduce((sum, item) => sum + item.bytes, 0);
    state.first = hours[0];
    state.last = hours[count - 1];
    state.next = count < hours.length ? hours[count] : null;
    state.file = 'kalshi_more_' + state.first + '_' + state.last + '.bin';
    state.status = 'ready';
    button();
    return describe();
  }

  function button() {
    let element = document.getElementById('pmxt-save');
    if (!element) {
      element = document.createElement('button');
      element.id = 'pmxt-save';
      element.style.cssText = 'position:fixed;top:24px;left:24px;z-index:99999;font:600 20px system-ui;padding:18px 28px;background:#1a56db;color:#fff;border:0;border-radius:8px;cursor:pointer';
      document.body.appendChild(element);
    }
    element.textContent = 'Save bundle ' + state.file;
    element.onclick = () => {
      if (state.status !== 'ready') return;
      const url = URL.createObjectURL(new Blob(state.slices.flatMap((item) => item.parts), {type: 'application/octet-stream'}));
      const link = document.createElement('a');
      link.href = url; link.download = state.file;
      document.body.appendChild(link); link.click(); link.remove();
      state.slices = []; state.saved = true; state.status = 'saved';
      element.textContent = 'Saved ' + state.file;
      setTimeout(() => URL.revokeObjectURL(url), 300000);
    };
  }

  const describe = () => state.status + ' | hours ' + state.first + ' to ' + state.last + ' | slices ' + (state.slices ? state.slices.length : 0) + ' | bytes ' + state.bytes + ' | hours done ' + state.hoursDone + ' | in flight ' + state.inFlight + ' | retries ' + state.retries + (state.lastError ? ' (last: ' + state.lastError + ')' : '') + ' | missing ' + (state.missing || []).length + ' | next ' + state.next + ' | file ' + state.file + (state.error ? ' | error ' + state.error : '');

  window.pmxtMore = {measure, prepare, state, describe, config, plans};
})();
