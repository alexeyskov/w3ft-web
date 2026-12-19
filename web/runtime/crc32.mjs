// Read large browser files incrementally for ZIP and MPQ checksums.
const TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; table[n] = c >>> 0; }
  return table;
})();
export function crc32(bytes, crc = 0) {
  crc = ~crc >>> 0;
  for (let i = 0; i < bytes.length; i++) crc = TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  return ~crc >>> 0;
}
const READ = 4 * 1024 * 1024;
export async function blobCrc(blob) {
  let crc = 0;
  for (let at = 0; at < blob.size; at += READ) crc = crc32(new Uint8Array(await blob.slice(at, Math.min(blob.size, at + READ)).arrayBuffer()), crc);
  return crc;
}
