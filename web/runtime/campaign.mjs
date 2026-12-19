// Classic Warcraft lists only campaigns with a 512-byte HM3W prefix. Some
// editors save a bare MPQ, and 1.31 adds fields unknown to 1.26's JASS VM.
// Prepare a view for the game at import time, keeping the download intact.
// MPQ v0 tables and sector layout: https://zezula.net/en/mpq/mpqformat.html
import {blobCrc} from './crc32.mjs';

const decoder = new TextDecoder(), encoder = new TextEncoder();
const read32 = (view, at) => view.getUint32(at, true);
const write32 = (view, at, value) => view.setUint32(at, value, true);
const bytes = async (blob, start, size) => new Uint8Array(await blob.slice(start, start + size).arrayBuffer());
const viewOf = data => new DataView(data.buffer, data.byteOffset, data.byteLength);

function cryptTable() {
  const table = new Uint32Array(0x500);
  let seed = 0x100001;
  function next() {
    seed = (seed * 125 + 3) % 0x2aaaab;
    return seed & 0xffff;
  }
  for (let i = 0; i < 256; i++) {
    for (let at = i; at < table.length; at += 256) table[at] = (next() << 16) | next();
  }
  return table;
}
const crypt = cryptTable();
function hash(name, column) {
  let key = 0x7fed7fed, seed = 0xeeeeeeee;
  for (const byte of encoder.encode(name.toUpperCase())) {
    key = (crypt[column * 256 + byte] ^ (key + seed)) >>> 0;
    seed = (byte + key + 33 * seed + 3) >>> 0;
  }
  return key;
}

function transform(data, key, encode = false) {
  const view = viewOf(data);
  let seed = 0xeeeeeeee;
  for (let at = 0; at + 4 <= data.length; at += 4) {
    seed = (seed + crypt[0x400 + (key & 255)]) >>> 0;
    const word = read32(view, at), transformed = (word ^ (key + seed)) >>> 0;
    write32(view, at, transformed);
    key = (((~key << 21) + 0x11111111) | (key >>> 11)) >>> 0;
    seed = ((encode ? word : transformed) + 33 * seed + 3) >>> 0;
  }
  return view;
}

// Decode only small metadata and script members. A bad sector cannot inflate
// beyond the declared destination or force the full campaign into memory.
async function inflate(sector, output) {
  if (sector.length === output.length) { output.set(sector); return; }
  if (sector[0] !== 2 || typeof DecompressionStream === 'undefined') throw Error('Unsupported MPQ sector');
  const stream = new Blob([sector.subarray(1)]).stream().pipeThrough(new DecompressionStream('deflate'));
  const reader = stream.getReader();
  let at = 0;
  try {
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      output.set(value, at);
      at += value.length;
    }
  } finally { await reader.cancel(); }
  if (at !== output.length) throw Error('Incomplete MPQ sector');
}

async function archive(file, base) {
  const header = await bytes(file, base, 32);
  if (header.length !== 32) return null;
  const view = viewOf(header);
  if (read32(view, 0) !== 0x1a51504d || read32(view, 4) < 32) return null;
  const shift = view.getUint16(14, true);
  const hashAt = read32(view, 16), blockAt = read32(view, 20);
  const slots = read32(view, 24), blocks = read32(view, 28);
  if (!slots || !blocks || slots > 0x100000 || blocks > 0x100000 || shift > 15 ||
      base + hashAt + slots * 16 > file.size || base + blockAt + blocks * 16 > file.size) return null;
  const hashes = transform(await bytes(file, base + hashAt, slots * 16), hash('(hash table)', 3));
  const table = transform(await bytes(file, base + blockAt, blocks * 16), hash('(block table)', 3));
  function find(name) {
    const a = hash(name, 1), b = hash(name, 2);
    for (let at = 0; at < hashes.byteLength; at += 16) {
      if (read32(hashes, at) !== a || read32(hashes, at + 4) !== b) continue;
      const index = read32(hashes, at + 12);
      if (index >= blocks) continue;
      const pos = index * 16, offset = read32(table, pos), packed = read32(table, pos + 4);
      const size = read32(table, pos + 8), flags = read32(table, pos + 12);
      if (flags & 0x80000000 && size && packed && base + offset + packed <= file.size) {
        return {name, index, offset, packed, size, flags};
      }
    }
    return null;
  }
  async function read(entry) {
    const {name, offset, packed, size, flags} = entry;
    if (size > 4 * 1024 * 1024 || packed > 5 * 1024 * 1024) {
      throw Error('Unsupported campaign member');
    }
    const raw = await bytes(file, base + offset, packed);
    if (flags === 0x80000000 && packed === size) return raw;
    const encrypted = Boolean(flags & 0x10000);
    // Only the multi-sector zlib layout is supported here.
    if (!(flags & 0x200) || (flags & 0x01000100)) throw Error('Unsupported campaign compression');
    let key = hash(name, 3);
    if (flags & 0x20000) key = ((key + offset) ^ size) >>> 0;
    const sector = 512 * 2 ** shift, count = Math.ceil(size / sector);
    const offsets = raw.subarray(0, 4 * (count + 1));
    if (encrypted) transform(offsets, key - 1);
    const positions = viewOf(offsets), output = new Uint8Array(size);
    for (let i = 0; i < count; i++) {
      const start = read32(positions, i * 4), end = read32(positions, i * 4 + 4);
      if (start < offsets.length || end <= start || end > packed) throw Error('Invalid MPQ sector');
      const data = raw.subarray(start, end);
      if (encrypted) transform(data, key + i);
      await inflate(data, output.subarray(i * sector, (i + 1) * sector));
    }
    return output;
  }
  return {file, base, header, blockAt, table, find, read};
}

// A part is either replacement bytes or a range of the original file. The
// database only stores small changes alongside the original Blob.
export function campaignBlob(original, parts) {
  if (!parts) return original;
  return new Blob(parts.map(part => part instanceof Uint8Array ? part : original.slice(part.start, part.end)));
}

// Append replacement members as uncompressed MPQ blocks. All other offsets
// (including position-dependent encrypted resources) retain their values.
async function replaceMembers(mpq, changes, original, start = 0) {
  const {header, table, base, blockAt, file} = mpq;
  const view = viewOf(header);
  if (view.getUint16(12, true) !== 0 || read32(view, 4) !== 32 || mpq.find('(signature)') ||
      blockAt < 32 || read32(view, 8) !== file.size - base) {
    throw Error('Cannot extend this MPQ');
  }
  const attrs = mpq.find('(attributes)');
  if (attrs) {
    const checksums = await mpq.read(attrs), values = viewOf(checksums);
    if (read32(values, 0) !== 100 || read32(values, 4) !== 1) throw Error('Unsupported MPQ attributes');
    for (const [member, parts] of changes) {
      write32(values, 8 + 4 * member.index, await blobCrc(campaignBlob(original, parts)));
    }
    changes.set(attrs, [checksums]);
  }
  const parts = [{start, end:start + base}, header, {start:start + base + 32, end:start + base + blockAt}];
  let size = file.size - base;
  for (const [member, content] of changes) {
    const length = content.reduce((n, part) => n + (part.byteLength ?? part.end - part.start), 0);
    const pos = member.index * 16;
    write32(table, pos, size);
    write32(table, pos + 4, length);
    write32(table, pos + 8, length);
    write32(table, pos + 12, 0x80000000);
    size += length;
  }
  if (size + base >= 0x80000000) throw Error('Campaign too large for classic file offsets');
  write32(view, 8, size);
  const encoded = new Uint8Array(table.buffer);
  transform(encoded, hash('(block table)', 3), true);
  parts.push(encoded, {start:start + base + blockAt + encoded.length, end:start + file.size});
  for (const content of changes.values()) parts.push(...content);
  return parts;
}

// MapInfo v28 (1.31) adds the editor's game version and the JASS/Lua
// selector to the v25 layout. Only JASS chapters can run in 1.26.
// https://github.com/Drake53/War3Net/blob/master/src/War3Net.Build.Core/Serialization/Binary/Info/MapInfo.cs
function classicInfo(data) {
  const view = viewOf(data);
  if (read32(view, 0) !== 28 || read32(view, 12) !== 1 || read32(view, 16) !== 31) return null;
  let at = 28;
  function strings(count) {
    for (let i = 0; i < count; i++) {
      const end = data.indexOf(0, at);
      if (end < 0) throw Error('Invalid map info');
      at = end + 1;
    }
  }
  strings(4); // name, author, description, player recommendation
  at += 65; // bounds, dimensions, flags, tileset and loading screen
  strings(4);
  at += 4; // game data set
  strings(4);
  at += 24; // fog and weather
  strings(1);
  at += 5; // lighting and water
  if (read32(view, at) !== 0 || read32(view, at + 4) > 12) return null;
  const result = new Uint8Array(data.length - 20);
  result.set(data.subarray(0, 12));
  write32(viewOf(result), 0, 25);
  result.set(data.subarray(28, at), 12);
  result.set(data.subarray(at + 4), at - 16);
  return result;
}

function classicScript(data) {
  // 1.26 rejects the entire script on an unknown camera constant. Omit
  // only standalone editor-generated settings for these four fields.
  const text = new TextDecoder('utf-8', {fatal:true, ignoreBOM:true}).decode(data);
  const camera = /^[ \t]*call\s+CameraSetupSetField\s*\(\s*gg_cam_\w+\s*,\s*CAMERA_FIELD_(?:NEARZ|LOCAL_(?:PITCH|YAW|ROLL))\s*,\s*[-\d.]+\s*,\s*[-\d.]+\s*\)[ \t]*$/gm;
  let result = text.replace(camera, '');
  if (result === text) return null;
  // Classic abilities start visible. A show-only call needs no action if
  // the map never hides an ability and defines no compatibility function.
  const show = /^[ \t]*call\s+BlzUnitHideAbility\s*\(\s*\w+\s*,\s*'\w{4}'\s*,\s*false\s*\)[ \t]*$/gm;
  const withoutShow = result.replace(show, '');
  if (!withoutShow.includes('BlzUnitHideAbility')) result = withoutShow;
  return encoder.encode(result);
}

async function classicChapters(mpq, info) {
  // The campaign metadata holds the chapter paths as NUL-terminated strings.
  const names = new Set(decoder.decode(info).split('\0').filter(name => /\.w3[xm]$/i.test(name)));
  const changes = new Map(), seen = new Set();
  if (names.size > 256) return null;
  let chapterBytes = 0, patchBytes = 0;
  for (const name of names) {
    const entry = mpq.find(name);
    if (!entry || seen.has(entry.index) || entry.flags !== 0x80000000 || entry.size !== entry.packed) continue;
    seen.add(entry.index);
    // Bound the work for overlapping blocks and highly compressed scripts.
    chapterBytes += entry.size;
    if (chapterBytes > mpq.file.size) return null;
    const start = mpq.base + entry.offset;
    const file = mpq.file.slice(start, start + entry.size);
    const chapter = await archive(file, 0);
    if (!chapter) continue;
    const mapInfo = chapter.find('war3map.w3i'), script = chapter.find('war3map.j');
    if (!mapInfo || !script) continue;
    const converted = classicInfo(await chapter.read(mapInfo));
    if (!converted) continue;
    const jass = classicScript(await chapter.read(script));
    if (!jass) continue;
    const members = new Map([[mapInfo, [converted]], [script, [jass]]]);
    const parts = await replaceMembers(chapter, members, mpq.file, start);
    for (const part of parts) patchBytes += part.byteLength ?? 0;
    if (patchBytes > 64 * 1024 * 1024) return null;
    changes.set(entry, parts);
  }
  return changes.size ? replaceMembers(mpq, changes, mpq.file) : null;
}

async function campaignTitle(mpq, info) {
  const end = info.indexOf(0, 12);
  if (end < 0) return null;
  const name = decoder.decode(info.subarray(12, end)), id = /^TRIGSTR_(\d+)$/i.exec(name);
  if (!id) return name;
  const strings = mpq.find('war3campaign.wts');
  if (!strings) return null;
  const text = decoder.decode(await mpq.read(strings));
  for (const match of text.matchAll(/^STRING\s+(\d+)\s*\{([^}]*)\}/gmi)) {
    if (Number(match[1]) === Number(id[1])) return match[2].trim();
  }
  return null;
}

function listingHeader(title) {
  const header = new Uint8Array(512);
  header.set(encoder.encode('HM3W'));
  // The original menu only reads 124 bytes, including the two trailing words.
  const {written} = encoder.encodeInto(title, header.subarray(8, 115));
  write32(viewOf(header), 9 + written, 1);
  write32(viewOf(header), 13 + written, 1);
  return header;
}

export async function prepareCampaign(file, fallbackName) {
  const prefix = await bytes(file, 0, 512);
  if (prefix.length < 32) return null;
  const magic = decoder.decode(prefix.subarray(0, 4));
  let base = 0;
  if (magic === 'HM3W') base = 512;
  else if (magic === 'MPQ\x1b') base = read32(viewOf(prefix), 8);
  const mpq = await archive(file, base);
  const description = mpq?.find('war3campaign.w3f');
  if (!description) return null;

  // Unknown compression or protected data may still be readable by the game.
  const info = await mpq.read(description).catch(() => null);
  const end = prefix.indexOf(0, 8);
  let title = magic === 'HM3W' && end > 8 ? decoder.decode(prefix.subarray(8, end)) : '';
  if ((!title || /^TRIGSTR_/i.test(title)) && info) title = await campaignTitle(mpq, info).catch(() => '');
  title = (title || '').replace(/\|c[0-9a-f]{8}|\|r/gi, '').replace(/\|n|[\x00-\x1f]/gi, ' ').trim().slice(0, 200);
  let parts = info ? await classicChapters(mpq, info).catch(() => null) : null;
  const adapted = !!parts;
  if (magic !== 'HM3W') {
    // Drop an optional MPQ user-data prefix only from the mounted view.
    const header = listingHeader(title || fallbackName);
    if (parts) parts[0] = header;
    else parts = [header, {start:base, end:file.size}];
  }
  return {title, parts, adapted};
}
