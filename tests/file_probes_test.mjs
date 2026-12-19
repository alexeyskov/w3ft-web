import test from 'node:test';
import assert from 'node:assert/strict';
import {WarcraftHost} from '../web/runtime/host.mjs';
import {FileProbes} from '../web/runtime/file-probes.mjs';

const INVALID = 0xffffffff;

// A broker and a guest worker over the same shared memory and thread state.
function setup() {
  const memory = new WebAssembly.Memory({initial: 8, maximum: 8, shared: true}), cpu = 0x1000, esp = 0x3000;
  const listed = ['Sound/Units/Hit.wav', 'Maps/Test.w3x'];
  const broker = new WarcraftHost({memory, listFiles: () => listed, fileSize: () => 4, readFile: () => new Uint8Array(4)});
  broker.base = 0x4000; broker.registerContext(cpu, 9);
  let heap = 0x20000; broker.exports = {wc3_guest_alloc(size) { const at = heap; heap += size; return at; }}; // errno's cell
  broker.thunks = [broker.handlers.get('kernel32.dll!GetFileAttributesA'), broker.handlers.get('msvcr80.dll!_fullpath'),
    broker.handlers.get('kernel32.dll!SetCurrentDirectoryA')];
  const worker = new WarcraftHost({memory}); worker.base = broker.base;
  worker.registerContext(cpu, 9, broker.threadContexts.get(cpu).buffer);
  const descriptors = broker.thunks.map(({dll, name, argc, convention}) => ({dll, name, argc, convention}));
  const counters = new SharedArrayBuffer(descriptors.length * 4);
  const probes = new FileProbes(worker, {descriptors, counters}, broker.fileVersion.buffer, cpu);
  const text = (pointer, value) => { broker.copyIn(pointer, new TextEncoder().encode(value + '\0')); return pointer; };
  // One guest call: answered by the worker, or by the broker and learned.
  const call = (id, args) => {
    broker.view.setUint32(cpu + 16, esp, true); broker.w32(esp, 0x123456); args.forEach((v, i) => broker.w32(esp + 4 + i * 4, v));
    broker.view.setUint32(cpu, 0xdeadbeef, true); broker.view.setUint32(cpu + 32, 0, true);
    const probe = probes.before(id, cpu);
    if (probe === true) return {local: true, eax: broker.view.getUint32(cpu, true), esp: broker.view.getUint32(cpu + 16, true), eip: broker.view.getUint32(cpu + 32, true)};
    broker.invoke(id, cpu);
    if (probe) probes.after(probe, cpu);
    return {local: false, eax: broker.view.getUint32(cpu, true), esp: broker.view.getUint32(cpu + 16, true), eip: broker.view.getUint32(cpu + 32, true)};
  };
  return {broker, worker, cpu, esp, call, text, counters, probes};
}

test('file probes replay the broker answer until files, folders or the directory change', () => {
  const {broker, cpu, esp, call, text, counters} = setup(), context = broker.threadContexts.get(cpu);
  const missing = text(0x5000, 'C:\\Warcraft III\\Hit.wav'), present = text(0x5100, 'C:\\Warcraft III\\Sound\\Units\\Hit.wav');
  const folder = text(0x5200, 'C:\\Warcraft III\\Sound');
  context.lastError = 0;
  assert.deepEqual(call(0, [missing]), {local: false, eax: INVALID, esp: esp + 8, eip: 0x123456});
  assert.equal(context.lastError, 2);
  context.lastError = 0;
  assert.deepEqual(call(0, [missing]), {local: true, eax: INVALID, esp: esp + 8, eip: 0x123456});
  assert.equal(context.lastError, 2, 'not found sets the last error as the broker does');
  assert.equal(call(0, [present]).eax, 0x80); context.lastError = 77;
  assert.deepEqual(call(0, [present]), {local: true, eax: 0x80, esp: esp + 8, eip: 0x123456});
  assert.equal(context.lastError, 77, 'success leaves the last error alone');
  assert.equal(call(0, [folder]).eax, 0x10); assert.equal(call(0, [folder]).local, true);
  assert.equal(new Uint32Array(counters)[0], 3);
  // A new file: the version advances and the broker answers again.
  broker.virtualFiles.set('hit.wav', new Uint8Array(1));
  assert.deepEqual(call(0, [missing]), {local: false, eax: 0x80, esp: esp + 8, eip: 0x123456});
  assert.equal(call(0, [missing]).local, true);
  // Rewriting a file keeps its attributes and the version.
  const version = Atomics.load(broker.fileVersion, 0);
  broker.virtualFiles.set('hit.wav', new Uint8Array(2)); assert.equal(Atomics.load(broker.fileVersion, 0), version);
  broker.virtualFiles.delete('hit.wav'); assert.equal(Atomics.load(broker.fileVersion, 0), version + 1);
  assert.deepEqual(call(0, [missing]), {local: false, eax: INVALID, esp: esp + 8, eip: 0x123456});
  // Relative paths follow the current directory.
  const relative = text(0x5300, 'Units\\Hit.wav');
  assert.equal(call(0, [relative]).eax, INVALID); assert.equal(call(0, [relative]).local, true);
  assert.equal(call(2, [folder]).eax, 1);
  assert.deepEqual(call(0, [relative]), {local: false, eax: 0x80, esp: esp + 8, eip: 0x123456});
  assert.equal(call(2, [folder]).eax, 1, 'the same directory again');
  assert.equal(call(0, [relative]).local, true);
});

test('_fullpath answers are replayed into the caller buffer', () => {
  const {broker, esp, call, text} = setup();
  const input = text(0x5000, 'Abilities\\Heal.wav'), out = 0x6000, full = 'C:\\Warcraft III\\Abilities\\Heal.wav';
  const read = () => broker.cstr(out);
  assert.deepEqual(call(1, [out, input, 260]), {local: false, eax: out, esp: esp + 4, eip: 0x123456});
  assert.equal(read(), full);
  broker.zero(out, 260);
  assert.deepEqual(call(1, [out, input, 260]), {local: true, eax: out, esp: esp + 4, eip: 0x123456});
  assert.equal(read(), full);
  // Too small a buffer is the broker's error (errno), never a replay.
  assert.deepEqual(call(1, [out, input, full.length]), {local: false, eax: 0, esp: esp + 4, eip: 0x123456});
  // A different buffer receives the same text.
  assert.equal(call(1, [out + 512, input, 260]).local, true);
  assert.equal(broker.cstr(out + 512), full);
});
