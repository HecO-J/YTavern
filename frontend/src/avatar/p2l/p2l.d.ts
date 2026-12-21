export interface P2LParameterRange {
  id: string;
  min: number;
  max: number;
  default: number;
}

export interface P2LView {
  zoom: number;
  x: number;
  y: number;
}

export declare class P2LPlayer {
  static create(canvas: HTMLCanvasElement, wasmUrl: string, rigUrl: string): Promise<P2LPlayer>;
  static fromBytes(canvas: HTMLCanvasElement, runtime: WebAssembly.Exports, bytes: Uint8Array, mipmaps?: boolean): Promise<P2LPlayer>;

  readonly width: number;
  readonly height: number;
  readonly clips: string[];
  readonly parameters: string[];
  readonly expressions: string[];
  readonly hitAreas: string[];
  readonly advancedFeatures: number;
  view: P2LView;

  parameterRanges(): P2LParameterRange[];
  parameterValues(): number[];
  poseGroups(): number[];
  showPose(group: number, entry: number): number;
  resetSimulation(): void;
  wind(x: number, y: number): void;
  behaviors(flags: number): void;
  play(id: string | null): void;
  clipFinished(): boolean;
  expression(id: string | null): void;
  setAdvanced(features: number): void;
  hitTest(clientX: number, clientY: number): string | null;
  lookAt(x: number, y: number): void;
  lipSync(level: number, enableBehaviors?: boolean): void;
  overrideParameter(id: string, value: number, weight: number): void;
  setParameter(id: string, value: number): void;
  start(): void;
  stop(): void;
  update(dt: number): void;
  draw(): void;
  dispose(): void;
}
