// Long compressed tracks (Warcraft's music and ambience) decoded a part at a
// time. A whole track as Web Audio PCM is 32-bit floats: a four-minute
// track takes about 95 MB at 48 kHz, and the next track was decoded while
// the last one was still held. On a phone that memory decided whether the
// page survived. Here only about 15 seconds at a time are decoded, and the
// next part while the current one plays.
//
// Each part is decoded from MPEG frames alone (no tags, no Xing frame), at
// the track's own sample rate, starting OVERLAP frames early: MP3 frames
// borrow bits from earlier ones and the decoder needs a frame to settle.
// Where two parts meet, their common samples are compared to find how this
// browser's decoder placed them (it may add a delay or drop a frame), and
// the parts cross-fade over FADE samples at the same point of the track.
import {mpegAudioFrames} from './mpeg-audio.mjs';

export const CHUNK_SECONDS = 15, OVERLAP = 12, SEARCH = 2, FADE = 256, WINDOW = 2048;
const MIN_CHUNKS = 3, RETAINED = 3;

const mono = (buffer, start, length) => {
  const out = new Float32Array(length), channels = buffer.numberOfChannels;
  for (let c = 0; c < channels; c++) {
    const data = buffer.getChannelData(c);
    for (let i = 0; i < length; i++) out[i] += (data[start + i] || 0) / channels;
  }
  return out;
};

// The lag (in samples, within ±range) at which `later` best repeats `earlier`:
// later[w0 + j] ≈ earlier[base + j + lag]. null when the window is silent or
// the match is poor, so a quiet passage does not move the seam.
export function bestLag(earlier, later, base, w0, range) {
  if (w0 < 0 || base - range < 0 || base + range + WINDOW > earlier.length || w0 + WINDOW > later.length) return null;
  const a = mono(later, w0, WINDOW), b = mono(earlier, base - range, WINDOW + 2 * range);
  let energyA = 0;
  for (const v of a) energyA += v * v;
  if (energyA < 1e-4) return null;
  const prefix = new Float64Array(b.length + 1);
  for (let i = 0; i < b.length; i++) prefix[i + 1] = prefix[i] + b[i] * b[i];
  const score = lag => {
    let sum = 0;
    for (let j = 0; j < WINDOW; j++) sum += a[j] * b[lag + j];
    const energyB = prefix[lag + WINDOW] - prefix[lag];
    return energyB > 0 ? sum / Math.sqrt(energyA * energyB) : -1;
  };
  // The page's main thread also answers the game's audio calls: the expected
  // lag is tried first, the whole search only when it does not fit.
  if (score(range) >= 0.995) return 0;
  let best = -1, bestLag = 0;
  for (let lag = 0; lag <= 2 * range; lag++) {
    const value = score(lag);
    if (value > best) { best = value; bestLag = lag - range; }
  }
  return best >= 0.9 ? bestLag : null;
}

export class EncodedStream {
  // decode(bytes, sampleRate, channels): Promise of an AudioBuffer at that rate.
  static async open(data, decode) {
    const parsed = mpegAudioFrames(data);
    if (!parsed || !parsed.info.frames) return null;
    const stream = new EncodedStream(data, parsed, decode);
    if (stream.chunkCount < MIN_CHUNKS) return null;
    const {buffer} = await stream.chunk(0);
    // A decoder that resamples or loses whole parts of a chunk is not one this
    // splicing can trust; the caller decodes the track whole instead.
    const expected = stream.chunkFrames * stream.frameSamples;
    if (buffer.sampleRate !== stream.sampleRate || Math.abs(buffer.length - expected) > 4 * stream.frameSamples) return null;
    return stream;
  }
  constructor(bytes, {info, offsets, ends}, decode) {
    this.isStream = true;
    this.bytes = bytes; this.offsets = offsets; this.ends = ends; this.decode = decode;
    this.frames = info.frames; this.frameSamples = info.samplesPerFrame;
    this.sampleRate = info.rate; this.numberOfChannels = info.channels;
    this.length = this.frames * this.frameSamples; this.duration = this.length / this.sampleRate;
    this.chunkFrames = Math.max(4 * OVERLAP, Math.round(CHUNK_SECONDS * this.sampleRate / this.frameSamples));
    this.chunkCount = Math.ceil(this.frames / this.chunkFrames);
    this.cache = new Map(); this.delta = 0;
  }
  firstFrame(k) { return k * this.chunkFrames; }
  prefix(k) { return Math.min(OVERLAP, this.firstFrame(k)); }
  // The track sample where chunk k takes over: two frames before its first
  // frame, inside the part both neighbours decode well.
  boundary(k) { return k <= 0 ? 0 : k >= this.chunkCount ? this.length : (this.firstFrame(k) - 2) * this.frameSamples; }
  chunkIndex(sample) {
    return Math.max(0, Math.min(this.chunkCount - 1, Math.floor((sample / this.frameSamples + 2) / this.chunkFrames)));
  }
  // {buffer, origin}: buffer sample i is track sample origin + i.
  chunk(k) {
    let entry = this.cache.get(k);
    if (!entry) {
      const from = this.firstFrame(k) - this.prefix(k), to = Math.min(this.frames, this.firstFrame(k + 1));
      // decodeAudioData takes its ArrayBuffer: a copy of this part's frames.
      const bytes = this.bytes.slice(this.offsets[from], this.ends[to - 1]);
      entry = Promise.resolve(this.decode(bytes, this.sampleRate, this.numberOfChannels))
        .then(async buffer => ({buffer, origin: await this.align(k, buffer)}));
      entry.catch(() => { if (this.cache.get(k) === entry) this.cache.delete(k); });
      this.cache.set(k, entry);
      // Only the parts around the one asked for stay; playing sources keep their own.
      for (const key of [...this.cache.keys()].sort((a, b) => Math.abs(b - k) - Math.abs(a - k)))
        if (this.cache.size > RETAINED && key !== k) this.cache.delete(key);
    }
    return entry;
  }
  async align(k, buffer) {
    const expected = (this.firstFrame(k) - this.prefix(k)) * this.frameSamples;
    if (k === 0) return 0;
    let prior = null;
    try { prior = await this.cache.get(k - 1); } catch {}
    if (prior) {
      // later[w0 + j] is track sample origin + w0 + j; in the earlier part that
      // is index origin + w0 + j - prior.origin.
      const w0 = 3 * this.frameSamples;
      const lag = bestLag(prior.buffer, buffer, expected + this.delta + w0 - prior.origin, w0, SEARCH * this.frameSamples);
      if (lag !== null) this.delta += lag;
    }
    return expected + this.delta;
  }
  // The track samples chunk k plays: from its boundary (half a fade early) to
  // the next boundary (half a fade late), never beyond what was decoded.
  segment(k, origin, length, start = null) {
    const last = k === this.chunkCount - 1;
    const from = Math.max(origin, start ?? this.boundary(k) - (k ? FADE / 2 : 0));
    const to = Math.min(origin + length, last ? this.length : this.boundary(k + 1) + FADE / 2);
    return {from, to, fadeIn: start === null && k > 0, fadeOut: !last};
  }
  release() { this.cache.clear(); }
}

// Plays a stream voice from voice.offset: parts are scheduled on the
// AudioContext clock as the previous part starts, so decoding stays one part
// ahead and never races ahead of playback. Returns the run (sources to stop).
export function playStream(context, voice, output, onEnded) {
  const stream = voice.buffer, rate = voice.playbackRate, sr = stream.sampleRate;
  const run = {sources: new Set(), stopped: false};
  const anchorTime = voice.startedAt, anchorSample = Math.round(voice.offset * sr);
  const when = (lap, sample) => anchorTime + (lap * stream.length + sample - anchorSample) / sr / rate;
  const chain = (lap, k, previous, start) => {
    stream.chunk(k).then(({buffer, origin}) => {
      if (run.stopped) return;
      const plan = stream.segment(k, origin, buffer.length, start);
      let begin = when(lap, plan.from);
      const finish = when(lap, plan.to), now = context.currentTime;
      let skip = 0, source = null;
      if (begin < now) { skip = (now - begin) * rate * sr; begin = now; }
      const next = () => {
        if (run.stopped) return;
        if (k + 1 < stream.chunkCount) chain(lap, k + 1, source, null);
        else if (voice.loop) chain(lap + 1, 0, source, 0);
        else if (!source) onEnded();
      };
      if (finish > begin + 1e-4) {
        source = context.createBufferSource(); source.buffer = buffer;
        if (source.playbackRate) source.playbackRate.value = rate;
        const gain = context.createGain(), fade = FADE / sr / rate;
        gain.gain.setValueAtTime(plan.fadeIn && !skip ? 0 : 1, begin);
        if (plan.fadeIn && !skip) gain.gain.linearRampToValueAtTime(1, begin + fade);
        if (plan.fadeOut) { gain.gain.setValueAtTime(1, Math.max(begin, finish - fade)); gain.gain.linearRampToValueAtTime(0, finish); }
        source.connect(gain); gain.connect(output);
        run.sources.add(source);
        source.onended = () => {
          source.ended = true; run.sources.delete(source); source.disconnect(); gain.disconnect();
          if (run.stopped) return;
          if (source.whenEnded) source.whenEnded();
          else if (!voice.loop && k === stream.chunkCount - 1) onEnded();
        };
        source.start(begin, (plan.from + skip - origin) / sr, (plan.to - plan.from - skip) / sr);
      }
      // The next part is decoded once this one sounds (its predecessor ended).
      if (!previous || previous.ended) next(); else previous.whenEnded = next;
    }, error => { if (!run.stopped) onEnded(error); });
  };
  chain(0, stream.chunkIndex(anchorSample), null, anchorSample);
  return run;
}

export function stopStream(run) {
  if (!run || run.stopped) return;
  run.stopped = true;
  for (const source of run.sources) { try { source.onended = null; source.stop(); } catch {} source.disconnect(); }
  run.sources.clear();
}
