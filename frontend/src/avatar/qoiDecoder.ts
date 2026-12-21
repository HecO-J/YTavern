/** Fast, allocation-conscious QOI (Quite OK Image) decoder for Unity stage frames. */

export interface QoiImage {
  width: number;
  height: number;
  channels: 3 | 4;
  rgba: Uint8ClampedArray;
}

/**
 * Decode a QOI image buffer into RGBA pixels, optionally reusing an existing output buffer.
 * Rejects invalid headers, truncated streams/end markers, and dimensions exceeding 4096x4096.
 */
export function decodeQoi(bytes: Uint8Array, reusableBuffer?: Uint8ClampedArray): QoiImage {
  // This function is also serialized into the inline stage worker. Keep it self-contained.
  const QOI_HEADER_BYTES = 14;
  const QOI_END_MARKER_BYTES = 8;
  const QOI_MIN_BYTES = QOI_HEADER_BYTES + QOI_END_MARKER_BYTES;
  const QOI_MAX_DIM = 4096;
  const QOI_MAX_PIXELS = QOI_MAX_DIM * QOI_MAX_DIM;

  if (!(bytes instanceof Uint8Array)) {
    throw new TypeError("QOI input must be a Uint8Array");
  }
  if (bytes.byteLength < QOI_MIN_BYTES) {
    throw new RangeError(
      `Truncated QOI payload: expected at least ${QOI_MIN_BYTES} bytes, got ${bytes.byteLength}`,
    );
  }
  if (
    bytes[0] !== 0x71 ||
    bytes[1] !== 0x6f ||
    bytes[2] !== 0x69 ||
    bytes[3] !== 0x66
  ) {
    throw new RangeError("Invalid QOI magic bytes (expected 'qoif')");
  }

  const width = ((bytes[4] << 24) | (bytes[5] << 16) | (bytes[6] << 8) | bytes[7]) >>> 0;
  const height = ((bytes[8] << 24) | (bytes[9] << 16) | (bytes[10] << 8) | bytes[11]) >>> 0;
  if (
    width === 0 ||
    height === 0 ||
    width > QOI_MAX_DIM ||
    height > QOI_MAX_DIM ||
    width * height > QOI_MAX_PIXELS
  ) {
    throw new RangeError(
      `QOI dimensions ${width}x${height} exceed maximum allowed ${QOI_MAX_DIM}x${QOI_MAX_DIM}`,
    );
  }

  const channels = bytes[12];
  if (channels !== 3 && channels !== 4) {
    throw new RangeError(`Unsupported QOI channel count: ${channels}`);
  }
  const colorspace = bytes[13];
  if (colorspace !== 0 && colorspace !== 1) {
    throw new RangeError(`Unsupported QOI colorspace: ${colorspace}`);
  }

  const endOffset = bytes.byteLength - QOI_END_MARKER_BYTES;
  for (let i = 0; i < 7; i++) {
    if (bytes[endOffset + i] !== 0x00) {
      throw new RangeError("Invalid or truncated QOI end marker");
    }
  }
  if (bytes[endOffset + 7] !== 0x01) {
    throw new RangeError("Invalid or truncated QOI end marker");
  }

  const totalBytes = width * height * 4;
  const rgba =
    reusableBuffer && reusableBuffer.length === totalBytes
      ? reusableBuffer
      : reusableBuffer && reusableBuffer.length > totalBytes
        ? reusableBuffer.subarray(0, totalBytes)
        : new Uint8ClampedArray(totalBytes);

  const index = new Uint8Array(64 * 4);
  let r = 0;
  let g = 0;
  let b = 0;
  let a = 255;

  let p = QOI_HEADER_BYTES;
  let outPos = 0;

  while (outPos < totalBytes) {
    if (p >= endOffset) {
      throw new RangeError("Truncated QOI pixel stream");
    }
    const tag = bytes[p++];
    if (tag === 0xfe) {
      if (p + 3 > endOffset) {
        throw new RangeError("Truncated QOI_OP_RGB chunk");
      }
      r = bytes[p++];
      g = bytes[p++];
      b = bytes[p++];
    } else if (tag === 0xff) {
      if (p + 4 > endOffset) {
        throw new RangeError("Truncated QOI_OP_RGBA chunk");
      }
      r = bytes[p++];
      g = bytes[p++];
      b = bytes[p++];
      a = bytes[p++];
    } else {
      const op = tag & 0xc0;
      if (op === 0x00) {
        const idx4 = (tag & 0x3f) * 4;
        r = index[idx4];
        g = index[idx4 + 1];
        b = index[idx4 + 2];
        a = index[idx4 + 3];
        rgba[outPos++] = r;
        rgba[outPos++] = g;
        rgba[outPos++] = b;
        rgba[outPos++] = a;
        continue;
      }
      if (op === 0x40) {
        r = (r + ((tag >> 4) & 0x03) - 2) & 0xff;
        g = (g + ((tag >> 2) & 0x03) - 2) & 0xff;
        b = (b + (tag & 0x03) - 2) & 0xff;
      } else if (op === 0x80) {
        if (p >= endOffset) {
          throw new RangeError("Truncated QOI_OP_LUMA chunk");
        }
        const b2 = bytes[p++];
        const dg = (tag & 0x3f) - 32;
        r = (r + dg + ((b2 >> 4) & 0x0f) - 8) & 0xff;
        g = (g + dg) & 0xff;
        b = (b + dg + (b2 & 0x0f) - 8) & 0xff;
      } else {
        const run = (tag & 0x3f) + 1;
        const runBytes = run * 4;
        if (outPos + runBytes > totalBytes) {
          throw new RangeError("QOI_OP_RUN exceeds image pixel count");
        }
        const idx4 = ((r * 3 + g * 5 + b * 7 + a * 11) & 63) * 4;
        index[idx4] = r;
        index[idx4 + 1] = g;
        index[idx4 + 2] = b;
        index[idx4 + 3] = a;
        for (let i = 0; i < run; i++) {
          rgba[outPos++] = r;
          rgba[outPos++] = g;
          rgba[outPos++] = b;
          rgba[outPos++] = a;
        }
        continue;
      }
    }

    const idx4 = ((r * 3 + g * 5 + b * 7 + a * 11) & 63) * 4;
    index[idx4] = r;
    index[idx4 + 1] = g;
    index[idx4 + 2] = b;
    index[idx4 + 3] = a;

    rgba[outPos++] = r;
    rgba[outPos++] = g;
    rgba[outPos++] = b;
    rgba[outPos++] = a;
  }

  if (p !== endOffset) {
    throw new RangeError(`Trailing bytes in QOI payload: consumed ${p}, expected ${endOffset}`);
  }

  return { width, height, channels, rgba };
}
