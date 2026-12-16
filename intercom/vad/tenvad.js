// TEN VAD's Web build (lib/Web/ten_vad.wasm) without its emscripten glue: the
// caller passes the compiled module in, as the relay does for opus.wasm
// (Workers can't compile wasm at runtime, and the glue fetches the .wasm by URL).
// The minified import/export names are those of ten_vad.wasm at ten-vad d3bf5b1.

export class TenVad {
  constructor(module, hop = 256, threshold = 0.5) {
    let mem;
    const heap = () => new Uint8Array(mem.buffer);
    const env = {
      a: () => { throw new Error("ten_vad abort"); },                 // abort
      b: () => 70,                                                    // fd_seek: ESPIPE
      c: (want) => {                                                  // emscripten_resize_heap
        want >>>= 0;
        const have = mem.buffer.byteLength;
        if (want <= have) return 1;
        try { mem.grow(Math.ceil((want - have) / 65536)); return 1; } catch { return 0; }
      },
      d: (fd, iov, iovcnt, pnum) => {                                 // fd_write: swallow
        const v = new Uint32Array(mem.buffer);
        let n = 0;
        for (let i = 0; i < iovcnt; i++) n += v[(iov >> 2) + i * 2 + 1];
        v[pnum >> 2] = n;
        return 0;
      },
      e: () => 52,                                                    // fd_close: ENOSYS
      f: (dst, src, n) => heap().copyWithin(dst, src, src + n),      // emscripten_memcpy_big
    };
    const x = new WebAssembly.Instance(module, { a: env }).exports;
    mem = x.g;
    x.h();                                                            // __wasm_call_ctors
    this.x = { malloc: x.i, free: x.j, create: x.k, process: x.l, destroy: x.m };
    this.mem = mem;
    this.hop = hop;
    this.hp = this.x.malloc(4);
    if (this.x.create(this.hp, hop, threshold) !== 0) throw new Error("ten_vad_create failed");
    this.h = new Uint32Array(mem.buffer, this.hp, 1)[0];
    this.inPtr = this.x.malloc(hop * 2);
    this.probPtr = this.x.malloc(4);
    this.flagPtr = this.x.malloc(4);
  }

  // One hop of 16 kHz int16 samples -> speech probability.
  process(samples) {
    new Int16Array(this.mem.buffer, this.inPtr, this.hop).set(samples);
    if (this.x.process(this.h, this.inPtr, this.hop, this.probPtr, this.flagPtr) !== 0) throw new Error("ten_vad_process failed");
    return new Float32Array(this.mem.buffer, this.probPtr, 1)[0];
  }

  free() {
    this.x.destroy(this.hp);
    for (const p of [this.hp, this.inPtr, this.probPtr, this.flagPtr]) this.x.free(p);
  }
}
