import {computed, signal} from "@preact/signals";
import type {SongEntry} from "../../services/apiSongs";

function fields(song: SongEntry) {
  return {
    title: song.title, aliases: song.aliases.join("，"), spontaneous: song.allow_spontaneous,
    start: String(song.highlight_start_s), end: String(song.highlight_end_s),
    offsetMs: song.vocal_offset_ms ?? 0, rawLyrics: "",
  };
}

type Fields = ReturnType<typeof fields>;
type Field = keyof Fields;
type Revisions = Partial<Record<Field | "savedLyrics", number>>;
const drafts = new Map<string, SongDraft>();

// A song has one reachable draft, even when its recording is replaced.
function songIdentity(song: SongEntry) {
  return JSON.stringify([song.character_id, song.id]);
}

// A replacement stem only invalidates the offset. Edits to the mix, lyrics
// and metadata still belong to the same recording.
export function songDraftKey(song: SongEntry) {
  return JSON.stringify([song.character_id, song.id, song.audio_sha256 || song.full_audio]);
}

function stemKey(song: SongEntry) {
  return JSON.stringify([song.vocal_audio, song.vocal_revision]);
}

export class SongDraft {
  readonly characterId: string;
  readonly songId: string;
  readonly recordingKey: string;
  readonly refreshLyrics = signal(0);
  readonly values;
  readonly saved;
  readonly alignment = signal<{message: string; afterSave: boolean; source: "auto" | "full" | "vocal"} | null>(null);
  readonly dirty = computed(() => {
    const v = this.values.value, base = this.saved.value;
    return {
      lyrics: v.rawLyrics !== base.rawLyrics,
      offset: v.offsetMs !== base.offsetMs,
      range: v.start !== base.start || v.end !== base.end,
      info: v.title !== base.title || v.aliases !== base.aliases || v.spontaneous !== base.spontaneous,
    };
  });
  readonly unsaved = computed(() => Object.values(this.dirty.value).some(Boolean));
  private stem: string;
  private revisions: Revisions = {};

  constructor(song: SongEntry, previous?: SongDraft) {
    this.characterId = song.character_id;
    this.songId = song.id;
    this.recordingKey = songDraftKey(song);
    this.stem = stemKey(song);
    const base = fields(song);
    const current = {...base};
    if (previous) {
      const old = previous.saved.peek(), edits = previous.values.peek();
      for (const key of Object.keys(base) as Field[]) {
        if (edits[key] === old[key]) continue;
        if (key === "offsetMs" && (previous.stem !== this.stem || song.vocal_source !== "manual")) continue;
        if ((key === "start" || key === "end") && song.kind !== "song") continue;
        // Until lyrics are read, even an intentionally emptied draft is dirty.
        if (key === "rawLyrics") base.rawLyrics = old.rawLyrics;
        Object.assign(current, {[key]: edits[key]});
      }
    }
    this.values = signal(current);
    this.saved = signal(base);
  }

  edit<K extends Field>(key: K, value: Fields[K]) {
    this.revisions = {...this.revisions, [key]: (this.revisions[key] ?? 0) + 1};
    this.values.value = {...this.values.peek(), [key]: value};
  }

  snapshot() { return this.revisions; }

  // A response advances the saved baseline even if the user has already
  // typed another version. Only fields untouched since submission can move.
  commit(at: Revisions, patch: Partial<Fields>, preserve?: ReadonlySet<Field>) {
    const accepted = {...patch};
    const revisions = {...this.revisions};
    if ("rawLyrics" in patch) revisions.savedLyrics = (revisions.savedLyrics ?? 0) + 1;
    for (const key of Object.keys(patch) as Field[]) {
      if (revisions[key] !== at[key] || preserve?.has(key)) delete accepted[key];
      // Invalidate reads started before this write, including in an older card.
      revisions[key] = (revisions[key] ?? 0) + 1;
    }
    this.revisions = revisions;
    this.saved.value = {...this.saved.peek(), ...patch};
    if (Object.keys(accepted).length) this.values.value = {...this.values.peek(), ...accepted};
  }

  reconcileLyrics(at: Revisions, rawLyrics: string) {
    // A newer save invalidates this read. Typing only protects the local text.
    if (at.savedLyrics !== this.revisions.savedLyrics) return false;
    this.commit(at, {rawLyrics}, this.dirty.peek().lyrics ? new Set(["rawLyrics"]) : undefined);
    return true;
  }

  reconcile(song: SongEntry) {
    const next = fields(song);
    const base = this.saved.peek(), current = this.values.peek();
    const stem = stemKey(song);
    const changed = stem !== this.stem;
    this.stem = stem;
    const patch: Partial<Fields> = {};
    const preserve = new Set<Field>();
    for (const key of Object.keys(next) as Field[]) {
      if (key === "rawLyrics") continue;
      const replaced = key === "offsetMs" && changed;
      if (!replaced && base[key] === next[key]) continue;
      Object.assign(patch, {[key]: next[key]});
      // Preserve local edits against unrelated list refreshes.
      if (!replaced && current[key] !== base[key]) preserve.add(key);
    }
    if (Object.keys(patch).length) this.commit(this.snapshot(), patch, preserve);
  }
}

export function getSongDraft(song: SongEntry) {
  const key = songIdentity(song);
  let draft = drafts.get(key);
  if (draft?.recordingKey !== songDraftKey(song)) {
    draft = new SongDraft(song, draft);
    drafts.set(key, draft);
  }
  return draft;
}

export function releaseCleanDraft(song: SongEntry, draft: SongDraft) {
  const key = songIdentity(song);
  if (drafts.get(key) === draft && !draft.unsaved.peek() && !draft.alignment.peek()) drafts.delete(key);
}

export function hasUnsavedSongDrafts(characterId: string) {
  for (const draft of drafts.values()) {
    if (draft.characterId === characterId && draft.unsaved.peek()) return true;
  }
  return false;
}

export function forgetSongDrafts(characterId: string, ids: ReadonlySet<string>) {
  for (const [key, draft] of drafts) {
    if (draft.characterId === characterId && ids.has(draft.songId)) drafts.delete(key);
  }
}
