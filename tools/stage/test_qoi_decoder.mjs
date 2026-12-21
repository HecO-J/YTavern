/** TDD unit tests for the frontend QOI decoder (`frontend/src/avatar/qoiDecoder.ts`). */
import assert from "node:assert/strict";
import test from "node:test";
import { decodeQoi } from "../../frontend/src/avatar/qoiDecoder.ts";

const QOI_END_MARKER = [0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01];

function makeQoiHeader(width, height, channels = 4, colorspace = 0) {
  const header = new Uint8Array(14);
  header[0] = 0x71; // 'q'
  header[1] = 0x6f; // 'o'
  header[2] = 0x69; // 'i'
  header[3] = 0x66; // 'f'
  const view = new DataView(header.buffer);
  view.setUint32(4, width, false);
  view.setUint32(8, height, false);
  header[12] = channels;
  header[13] = colorspace;
  return header;
}

function buildQoiFile(width, height, channels, colorspace, chunks, endMarker = QOI_END_MARKER) {
  const header = makeQoiHeader(width, height, channels, colorspace);
  const out = new Uint8Array(header.length + chunks.length + endMarker.length);
  out.set(header, 0);
  out.set(chunks, header.length);
  out.set(endMarker, header.length + chunks.length);
  return out;
}

function buildSyntheticAllOpsQoi() {
  // 5x2 RGBA image exercising all 6 QOI chunk ops:
  //   0: OP_RGB   (10, 20, 30, 255)   [hash=9]
  //   1: OP_DIFF  (11, 19, 28, 255)   [dr=+1, dg=-1, db=-2]
  //   2: OP_LUMA  (31, 34, 48, 255)   [dg=+15, dr-dg=+5, db-dg=+5]
  // 3-4: OP_RUN   (31, 34, 48, 255)   x2
  //   5: OP_RGBA  (120, 61, 200, 128) [semi-transparent alpha, hash=17]
  //   6: OP_INDEX index[9] -> (10, 20, 30, 255)
  //   7: OP_RGBA  (10, 20, 30, 0)     [transparent alpha]
  // 8-9: OP_RUN   (10, 20, 30, 0)     x2
  const chunks = [
    0xfe, 10, 20, 30,        // OP_RGB
    0x74,                    // OP_DIFF: 0x40 | (3<<4) | (1<<2) | 0
    0xaf, 0xdd,              // OP_LUMA: 0x80 | (15+32), ((5+8)<<4) | (5+8)
    0xc1,                    // OP_RUN: run=2
    0xff, 120, 61, 200, 128, // OP_RGBA
    0x09,                    // OP_INDEX: slot 9
    0xff, 10, 20, 30, 0,     // OP_RGBA
    0xc1,                    // OP_RUN: run=2
  ];
  const expectedRgba = new Uint8ClampedArray([
    10, 20, 30, 255,
    11, 19, 28, 255,
    31, 34, 48, 255,
    31, 34, 48, 255,
    31, 34, 48, 255,
    120, 61, 200, 128,
    10, 20, 30, 255,
    10, 20, 30, 0,
    10, 20, 30, 0,
    10, 20, 30, 0,
  ]);
  return {
    bytes: buildQoiFile(5, 2, 4, 0, chunks),
    expectedRgba,
  };
}

test("decodes valid RGBA QOI image with alpha channel intact", () => {
  const { bytes, expectedRgba } = buildSyntheticAllOpsQoi();
  const decoded = decodeQoi(bytes);
  assert.equal(decoded.width, 5);
  assert.equal(decoded.height, 2);
  assert.equal(decoded.channels, 4);
  assert.ok(decoded.rgba instanceof Uint8ClampedArray);
  assert.deepEqual(Array.from(decoded.rgba), Array.from(expectedRgba));
});

test("decodes valid RGB (channels=3) QOI image with opaque alpha", () => {
  // 2x1 RGB image: (255, 128, 0) via OP_RGB, then (254, 129, 1) via OP_DIFF (-1, +1, +1)
  const chunks = [
    0xfe, 255, 128, 0,
    0x40 | (1 << 4) | (3 << 2) | 3,
  ];
  const bytes = buildQoiFile(2, 1, 3, 1, chunks);
  const decoded = decodeQoi(bytes);
  assert.equal(decoded.width, 2);
  assert.equal(decoded.height, 1);
  assert.equal(decoded.channels, 3);
  assert.deepEqual(Array.from(decoded.rgba), [255, 128, 0, 255, 254, 129, 1, 255]);
});

test("reuses provided Uint8ClampedArray buffer without reallocation", () => {
  const { bytes, expectedRgba } = buildSyntheticAllOpsQoi();
  const reusable = new Uint8ClampedArray(5 * 2 * 4);
  const decoded = decodeQoi(bytes, reusable);
  assert.strictEqual(decoded.rgba, reusable);
  assert.strictEqual(decoded.rgba.buffer, reusable.buffer);
  assert.deepEqual(Array.from(decoded.rgba), Array.from(expectedRgba));

  const larger = new Uint8ClampedArray(64);
  const shrunk = decodeQoi(bytes, larger);
  assert.strictEqual(shrunk.rgba.buffer, larger.buffer);
  assert.equal(shrunk.rgba.length, expectedRgba.length);
  assert.deepEqual(Array.from(shrunk.rgba), Array.from(expectedRgba));
});

test("rejects invalid magic bytes with RangeError/Error", () => {
  const { bytes } = buildSyntheticAllOpsQoi();
  bytes[0] = 0x70; // 'p' instead of 'q'
  assert.throws(() => decodeQoi(bytes), Error);

  const badMagic = new Uint8Array(bytes.length);
  badMagic.set(bytes);
  badMagic[0] = 0x89;
  badMagic[1] = 0x50;
  badMagic[2] = 0x4e;
  badMagic[3] = 0x47;
  assert.throws(() => decodeQoi(badMagic), /magic|qoif/i);
});

test("rejects truncated payload cleanly", () => {
  const { bytes } = buildSyntheticAllOpsQoi();
  // Too short for header + end marker
  assert.throws(() => decodeQoi(bytes.subarray(0, 10)), Error);
  // Missing/truncated end marker
  assert.throws(() => decodeQoi(bytes.subarray(0, bytes.length - 3)), Error);
  // Corrupted end marker
  const badMarker = new Uint8Array(bytes);
  badMarker[badMarker.length - 1] = 0x02;
  assert.throws(() => decodeQoi(badMarker), Error);
  // Valid header + valid end marker, but truncated pixel chunk stream
  const shortBody = buildQoiFile(5, 2, 4, 0, [0xfe, 10, 20]);
  assert.throws(() => decodeQoi(shortBody), Error);
});

test("rejects oversized dimensions (> 4096x4096) without allocating", () => {
  const tooWide = buildQoiFile(4097, 1, 4, 0, []);
  assert.throws(() => decodeQoi(tooWide), RangeError);

  const tooTall = buildQoiFile(1, 4097, 4, 0, []);
  assert.throws(() => decodeQoi(tooTall), RangeError);

  const huge = buildQoiFile(0xffffffff, 0xffffffff, 4, 0, []);
  assert.throws(() => decodeQoi(huge), RangeError);

  const zeroDim = buildQoiFile(0, 10, 4, 0, []);
  assert.throws(() => decodeQoi(zeroDim), RangeError);
});
