import { QoiWorkerClient } from "../qoiWorkerClient";

function isWebpFrame(bytes: Uint8Array): boolean {
  return (
    bytes.byteLength >= 12 &&
    bytes[0] === 0x52 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x46 &&
    bytes[8] === 0x57 &&
    bytes[9] === 0x45 &&
    bytes[10] === 0x42 &&
    bytes[11] === 0x50
  );
}

async function decodeWebpFrame(bytes: Uint8Array, rawData: unknown): Promise<ImageBitmap | HTMLImageElement> {
  const blob =
    rawData instanceof ArrayBuffer
      ? new Blob([rawData], { type: "image/webp" })
      : new Blob([new Uint8Array(bytes)], { type: "image/webp" });
  if (typeof createImageBitmap === "function") {
    return await createImageBitmap(blob);
  }
  const url = URL.createObjectURL(blob);
  try {
    const img = new Image();
    img.decoding = "async";
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve();
      img.onerror = () => reject(new Error("WebP image decode failed"));
      img.src = url;
    });
    return img;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Owns the worker and bitmap lifetime, including frames invalidated mid-decode. */
export class UnityFrameDecoder {
  private readonly worker = new QoiWorkerClient();
  private readonly ctx: CanvasRenderingContext2D | null;

  constructor(private readonly canvas: HTMLCanvasElement) {
    // Both the worker's ImageData bitmaps and decoded WebP are CPU sources.
    // Keep the native pixels readable by the 1px Warudo probe, without a
    // second canvas, downsampling or a GPU fence on every hover.
    this.ctx = canvas.getContext("2d", { alpha: true, willReadFrequently: true });
  }

  async draw(data: unknown, transfer: boolean, current: () => boolean, onWebp: () => void) {
    let bytes: Uint8Array;
    if (data instanceof ArrayBuffer) {
      bytes = new Uint8Array(data);
    } else if (ArrayBuffer.isView(data)) {
      bytes = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
    } else if (data instanceof Blob) {
      bytes = new Uint8Array(await data.arrayBuffer());
    } else {
      throw new TypeError("Unsupported binary stream frame payload");
    }
    if (!current()) return;
    const { canvas, ctx } = this;
    if (!ctx) throw new Error("Canvas unavailable");
    const size = bytes.byteLength;
    const webp = isWebpFrame(bytes);
    if (webp) onWebp();
    const frame = webp ? await decodeWebpFrame(bytes, data) : await this.worker.decode(bytes, transfer);
    if (!frame) return;
    try {
      if (!current()) return;
      const { width, height } = frame;
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      if ("rgba" in frame) {
        const { rgba } = frame;
        const pixels = new Uint8ClampedArray(rgba.buffer as ArrayBuffer, rgba.byteOffset, rgba.length);
        ctx.putImageData(new ImageData(pixels, width, height), 0, 0);
      } else {
        // A full-size copy also replaces transparent pixels. Resizing resets context state.
        ctx.globalCompositeOperation = "copy";
        ctx.drawImage(frame, 0, 0);
        // Chromium defers rasterizing even CPU drawImage calls until the
        // first consumer. Finish that work here while the bitmap is alive,
        // so a later pointer probe never has to rasterize a full frame.
        ctx.getImageData(0, 0, 1, 1);
      }
      return size;
    } finally {
      if ("close" in frame) frame.close();
    }
  }

  /** Only probe the first picture after a load acknowledgement, never the steady-state stream. */
  hasVisiblePixels(): boolean {
    const { ctx, canvas: { width, height } } = this;
    if (!ctx || !width || !height) return false;
    const pixels = ctx.getImageData(0, 0, width, height).data;
    for (let i = 3; i < pixels.length; i += 4) {
      if (pixels[i] !== 0) return true;
    }
    return false;
  }

  clear(): void {
    this.ctx?.clearRect(0, 0, this.canvas.width, this.canvas.height);
  }

  dispose(): void {
    this.worker.dispose();
  }
}
