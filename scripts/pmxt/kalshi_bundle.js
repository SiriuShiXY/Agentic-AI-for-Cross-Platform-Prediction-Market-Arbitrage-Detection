// Kalshi slice bundler for pmxt's hourly order-book archive (https://archive.pmxt.dev, CC BY 4.0).
//
// Use it when r2kalshi.pmxt.dev cannot be reached from the terminal but opens in a browser.
// Open any address on https://r2kalshi.pmxt.dev/ (its "not found" page will do), paste this file
// into the console, then:
//
//   await pmxtBundle.prepare('2026-05-14T14', '2026-06-11T03')
//
// It reads, for every hour, the Parquet footer and the row groups that can hold the
// KXFEDDECISION tickers, stops once about `limit` bytes are in memory, and shows a
// "Save bundle" button. A download needs a click: press it, then call prepare again from
// `pmxtBundle.state.next` for the hours that did not fit. Unpack the saved files with
//
//   pmxt_fed.py kalshi-bundles <file> --out <folder>
(() => {
  const PREFIX = 'KXFEDDECISION-';
  const TAIL = 65536; // the Parquet reader asks for the last 64 KiB first
  const text = (bytes) => new TextDecoder().decode(bytes);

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

  async function get(name, rangeHeader) {
    for (let attempt = 0; ; attempt++) {
      try {
        const response = await fetch('/' + name, {headers: {Range: rangeHeader}});
        if (response.status === 404) return null;
        if (response.status !== 206) throw new Error(name + ': status ' + response.status);
        return {bytes: new Uint8Array(await response.arrayBuffer()), total: Number((response.headers.get('content-range') || '/0').split('/')[1])};
      } catch (error) {
        if (attempt >= 4) throw error;
        await new Promise((resolve) => setTimeout(resolve, 1000 * (attempt + 1)));
      }
    }
  }

  // One hour as a self-describing slice: header (JSON) followed by the byte ranges it lists.
  async function slice(hour) {
    const name = 'kalshi_orderbook_' + hour + '.parquet';
    const end = await get(name, 'bytes=-' + TAIL);
    if (!end) return null;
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
    const pieces = [{offset: 0, bytes: new TextEncoder().encode('PAR1')}];
    const groups = [];
    for (const [index, group] of meta[4].entries()) {
      const stats = group[1][ticker][3][12];
      const low = text(stats[6] || stats[2]), high = text(stats[5] || stats[1]);
      if (!(low <= PREFIX + '\x7f' && high >= PREFIX)) continue;
      const starts = group[1].map((chunk) => chunk[3][11] !== undefined ? chunk[3][11] : chunk[3][9]);
      const from = Math.min(...starts), to = Math.max(...group[1].map((chunk, i) => starts[i] + chunk[3][7]));
      pieces.push({offset: from, bytes: (await get(name, 'bytes=' + from + '-' + (to - 1))).bytes});
      groups.push(index);
    }
    pieces.push({offset: size - tail.length, bytes: tail});
    const header = new TextEncoder().encode(JSON.stringify({name, size, groups, pieces: pieces.map((piece) => ({offset: piece.offset, length: piece.bytes.length}))}));
    const length = new Uint8Array(4);
    new DataView(length.buffer).setUint32(0, header.length, true);
    const parts = [new TextEncoder().encode('PQSLICE1'), length, header, ...pieces.map((piece) => piece.bytes)];
    return {hour, parts, bytes: parts.reduce((sum, part) => sum + part.length, 0)};
  }

  const hoursBetween = (start, end) => {
    const out = [];
    for (let t = Date.parse(start + ':00:00Z'); t <= Date.parse(end + ':00:00Z'); t += 3600000) out.push(new Date(t).toISOString().slice(0, 13));
    return out;
  };

  const state = {status: 'idle'};

  async function prepare(start, end, limit = 800e6, workers = 6) {
    const hours = hoursBetween(start, end);
    Object.assign(state, {status: 'fetching', slices: [], bytes: 0, missing: [], error: null, saved: false, first: null, last: null, next: null, file: null});
    const done = new Map();
    let cursor = 0, stop = false;
    async function worker() {
      while (!stop && cursor < hours.length) {
        const index = cursor++;
        try { done.set(index, await slice(hours[index])); } catch (error) { state.error = hours[index] + ': ' + error; stop = true; return; }
        let held = 0;
        for (const item of done.values()) held += item ? item.bytes : 0;
        state.bytes = held;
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
    state.file = 'kalshi_fed_' + state.first + '_' + state.last + '.bin';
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

  const describe = () => state.status + ' | hours ' + state.first + ' to ' + state.last + ' | slices ' + (state.slices ? state.slices.length : 0) + ' | bytes ' + state.bytes + ' | missing ' + (state.missing || []).length + ' | next ' + state.next + ' | file ' + state.file + (state.error ? ' | error ' + state.error : '');

  window.pmxtBundle = {prepare, state, describe};
})();
