import { decodeQoi, type QoiImage } from "./qoiDecoder.ts";

export type DecodedStageFrame = QoiImage | ImageBitmap;

interface Job {
  bytes: Uint8Array;
  transfer: boolean;
  resolve: (frame: DecodedStageFrame | null) => void;
  reject: (error: Error) => void;
}

// Serialize the same standalone decoder used by the synchronous path. Both
// esbuild IIFEs and Vite thus need only the main script, including offline.
const workerSource = `
const decode = (${decodeQoi.toString()});
let pixels;
self.onmessage = async ({data: bytes}) => {
  try {
    const { width, height, rgba } = decode(bytes, pixels);
    pixels = rgba;
    let bitmap;
    try {
      bitmap = await createImageBitmap(new ImageData(rgba, width, height));
    } catch {
      self.postMessage({retry: bytes}, [bytes.buffer]);
      return;
    }
    self.postMessage({bitmap}, [bitmap]);
  } catch (err) {
    self.postMessage({error: String(err)});
  }
};
self.postMessage({ready: typeof createImageBitmap === "function"});
`;

export class QoiWorkerClient {
  private worker?: Worker;
  private url?: string;
  private ready = false;
  private disposed = false;
  private active?: Job;
  private pending?: Job;

  constructor() {
    if (typeof Worker === "undefined" || typeof createImageBitmap !== "function") return;
    try {
      this.url = URL.createObjectURL(new Blob([workerSource], {type: "text/javascript"}));
      this.worker = new Worker(this.url);
      this.worker.onerror = (event) => {
        event.preventDefault();
        this.stopWorker();
        const job = this.active;
        this.active = undefined;
        if (job && !this.pending && job.bytes.byteLength) this.pending = job;
        else if (job && !this.pending) job.reject(new Error("Stage worker interrupted"));
        else job?.resolve(null);
        this.pump();
      };
      this.worker.onmessage = ({data}) => {
        if ("ready" in data) {
          this.ready = data.ready;
          if (!this.ready) this.stopWorker();
        } else {
          const job = this.active;
          this.active = undefined;
          if (!job || this.pending || this.disposed) {
            data.bitmap?.close();
            job?.resolve(null);
          } else if (data.error) {
            job.reject(new Error(data.error));
          } else if (data.retry) {
            this.stopWorker();
            this.pending = {...job, bytes: data.retry};
          } else {
            job.resolve(data.bitmap);
          }
        }
        this.pump();
      };
    } catch {
      this.stopWorker();
    }
  }

  decode(bytes: Uint8Array, transfer = false): Promise<DecodedStageFrame | null> {
    if (this.disposed) return Promise.resolve(null);
    return new Promise((resolve, reject) => {
      this.pending?.resolve(null);
      this.pending = {bytes, transfer, resolve, reject};
      this.pump();
    });
  }

  private pump() {
    if (!this.pending || this.active || (this.worker && !this.ready)) return;
    const job = this.pending;
    this.pending = undefined;
    if (this.worker) {
      try {
        this.worker.postMessage(job.bytes, job.transfer ? [job.bytes.buffer] : []);
        this.active = job;
        return;
      } catch {
        this.stopWorker();
      }
    }
    try {
      job.resolve(decodeQoi(job.bytes));
    } catch (error) {
      job.reject(error as Error);
    }
  }

  private stopWorker() {
    this.worker?.terminate();
    this.worker = undefined;
    if (this.url) URL.revokeObjectURL(this.url);
    this.url = undefined;
  }

  dispose() {
    this.disposed = true;
    this.stopWorker();
    this.active?.resolve(null);
    this.pending?.resolve(null);
    this.active = this.pending = undefined;
  }
}

export { QoiWorkerClient as QoiWorkerDecoder };
