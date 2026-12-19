// Storm looks for a loose file before it reads one from an MPQ (the game
// allows local files): for every sound the game plays it resolves up to four
// paths (_fullpath) and asks for their attributes (GetFileAttributesA). In a
// large battle that is dozens of synchronous broker calls a frame.
//
// A guest worker replays the broker's own earlier answer to the same text
// while the broker's file-system version is unchanged. kernel.mjs advances the
// version whenever an answer could change: a file is created, renamed or
// deleted, a folder is created or removed, or the current directory changes.
// Errors other than "not found", a missing output buffer and anything unusual
// still go to the broker.
const LIMIT = 4096, INVALID = 0xffffffff, PATH = 1024;

export class FileProbes {
  constructor(host, {descriptors, counters}, version, cpu) {
    this.host = host; this.cpu = cpu >>> 0; this.version = new Int32Array(version, 0, 1); this.counts = new Uint32Array(counters);
    this.kinds = new Map(); this.answers = new Map();
    descriptors.forEach((descriptor, id) => {
      if (!descriptor) return;
      const name = descriptor.dll.toLowerCase() + '!' + descriptor.name;
      if (name === 'kernel32.dll!GetFileAttributesA' && descriptor.argc === 1 && descriptor.convention === 'stdcall') this.kinds.set(id, 1);
      else if (name === 'msvcr80.dll!_fullpath' && descriptor.argc === 3 && descriptor.convention === 'cdecl') this.kinds.set(id, 2);
    });
  }
  // The guest's bytes up to NUL as a string key, or null.
  _text(pointer) {
    if (!pointer) return null;
    const h = this.host; let at;
    try { at = h.check(pointer, 1); } catch { return null; }
    const bytes = h._bytes, end = Math.min(bytes.length, at + PATH);
    let i = at, key = '';
    while (i < end && bytes[i]) key += String.fromCharCode(bytes[i++]);
    if (i >= end) return null;
    try { h.check(pointer, i - at + 1); } catch { return null; }
    return key;
  }
  // true: answered here; otherwise the pending call to learn from, or null.
  before(id, cpu) {
    const kind = this.kinds.get(id); if (!kind || cpu !== this.cpu) return null;
    const h = this.host, view = h.view, esp = view.getUint32(cpu + 16, true);
    let stack; try { stack = h.check(esp, kind === 1 ? 8 : 16); } catch { return null; }
    const v = h._view, returnAddress = v.getUint32(stack, true), first = v.getUint32(stack + 4, true);
    const key = this._text(kind === 1 ? first : v.getUint32(stack + 8, true)); if (key === null) return null;
    const version = Atomics.load(this.version, 0), stored = this.answers.get(kind + key);
    if (stored && stored.version === version) {
      if (kind === 1) {
        if (stored.result === INVALID) h.threadContexts.get(cpu).lastError = stored.error;
        view.setUint32(cpu, stored.result, true); view.setUint32(cpu + 16, esp + 8, true);
      } else {
        const out = first, capacity = v.getUint32(stack + 12, true), bytes = stored.bytes;
        if (!out || capacity < bytes.length + 1) return this._pending(kind, key, version, out);
        let at; try { at = h.check(out, bytes.length + 1); } catch { return this._pending(kind, key, version, out); }
        h._bytes.set(bytes, at); h._bytes[at + bytes.length] = 0;
        view.setUint32(cpu, out, true); view.setUint32(cpu + 16, esp + 4, true);
      }
      view.setUint32(cpu + 32, returnAddress, true);
      Atomics.add(this.counts, id, 1);
      return true;
    }
    return this._pending(kind, key, version, kind === 2 ? first : 0);
  }
  // A new object each time: a guest callback during the broker call can
  // make another probe on this thread before the first one returns.
  _pending(kind, key, version, out) { return {kind, key, version, out}; }
  // After the broker answered: keep the answer if nothing changed meanwhile.
  after(pending, cpu) {
    if (Atomics.load(this.version, 0) !== pending.version) return;
    const h = this.host, result = h.view.getUint32(cpu, true);
    let answer;
    if (pending.kind === 1) {
      const error = result === INVALID ? h.threadContexts.get(cpu).lastError : 0;
      if (result === INVALID && error !== 2) return;
      answer = {version: pending.version, result, error};
    } else {
      if (!pending.out || result !== pending.out) return;
      const text = this._text(result); if (text === null) return;
      answer = {version: pending.version, bytes: Uint8Array.from(text, c => c.charCodeAt(0))};
    }
    if (this.answers.size >= LIMIT) this.answers.clear();
    this.answers.set(pending.kind + pending.key, answer);
  }
}
