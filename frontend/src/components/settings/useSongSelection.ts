import {signal} from "@preact/signals";
import {useCallback, useMemo, useState} from "preact/hooks";
import type {SongEntry} from "../../services/apiSongs";
import type {BgmTrackItem} from "../../types";

type FilterMode = "all" | "unseparated" | "no_lrc" | "in_bgm" | "error";

export const requestedSongId = signal("");
export const songPageSize = 32;
const normalize = (text: string) => text.normalize("NFKC").toLowerCase();

export function indexSongs(rows: readonly SongEntry[]) {
  const byId = new Map<string, SongEntry>();
  const positions = new Map<string, number>();
  const names = rows.map((song, i) => {
    byId.set(song.id, song);
    positions.set(song.id, i);
    return [song.title, ...song.aliases].map(normalize).join("\0");
  });
  return {rows, byId, positions, names};
}

export function searchSongs(index: ReturnType<typeof indexSongs>, search: string, filter: FilterMode = "all",
    bgmSongIds?: ReadonlySet<string>) {
  const q = normalize(search.trim());
  if (!q && filter === "all") return index.rows;
  return index.rows.filter((s, i) => {
    if (q && !index.names[i].includes(q)) return false;
    if (filter === "unseparated") return s.kind === "song" && !s.vocal_audio;
    if (filter === "no_lrc") return !s.lrc_file && !s.plain_draft;
    if (filter === "in_bgm") return bgmSongIds?.has(s.id);
    if (filter === "error") return s.vocal_status === "error";
    return true;
  });
}

export function filterSongs(rows: readonly SongEntry[], search: string, filter: FilterMode, bgmSongIds: ReadonlySet<string>) {
  return searchSongs(indexSongs(rows), search, filter, bgmSongIds);
}

// Keep off-page priorities bounded even when all 1,500 songs are checked.
// Never let a pinned row escape the user's current filter.
export function songWindow(rows: readonly SongEntry[], page: number, priority: readonly string[],
    expanded: ReadonlySet<string>, checked: readonly string[]) {
  const first = page * songPageSize;
  const visible = rows.slice(first, first + songPageSize);
  if (visible.length === rows.length) return visible;
  const pinned = new Set([...priority, ...Array.from(expanded).slice(-8), ...checked.slice(0, 6)]);
  for (const row of visible) pinned.delete(row.id);
  const extra = pinned.size ? rows.filter(row => pinned.has(row.id)) : [];
  return [...extra, ...visible];
}

export function toggleSong(ids: readonly string[], id: string) {
  return ids.includes(id) ? ids.filter(value => value !== id) : [...ids, id];
}

// Hidden rows keep their state, but a batch must only target visible songs.
export function visibleSelection(rows: readonly SongEntry[], checked: readonly string[], expanded: readonly string[]) {
  const visible = new Set(rows.map(row => row.id));
  const validChecked = checked.filter(id => visible.has(id));
  return {
    validChecked,
    checked: new Set(validChecked),
    expanded: new Set(expanded.filter(id => visible.has(id))),
    allSelected: rows.length > 0 && validChecked.length === rows.length,
  };
}

export function useSongSelection(rows: readonly SongEntry[], bgmList: readonly BgmTrackItem[]) {
  const [expandedIds, setExpandedIds] = useState<string[]>([]);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [search, updateSearch] = useState("");
  const [filter, updateFilter] = useState<FilterMode>("all");
  const index = useMemo(() => indexSongs(rows), [rows]);
  const [pageIndex, setPage] = useState(() => Math.floor((index.positions.get(requestedSongId.peek()) ?? 0) / songPageSize));
  const [overwriteBatch, setOverwriteBatch] = useState(false);

  const bgmSongIds = useMemo(() => {
    const set = new Set<string>();
    for (const t of bgmList) {
      if (t.source === "song" && t.song_id) set.add(t.song_id);
    }
    return set;
  }, [bgmList]);

  const filteredRows = useMemo(() => searchSongs(index, search, filter, bgmSongIds), [index, search, filter, bgmSongIds]);
  const pageCount = Math.ceil(filteredRows.length / songPageSize);
  const page = Math.max(0, Math.min(pageIndex, pageCount - 1));
  const selection = useMemo(() => visibleSelection(filteredRows, checkedIds, expandedIds), [filteredRows, checkedIds, expandedIds]);

  return {
    ...selection, filteredRows, bgmSongIds, index, page, pageCount, setPage, search, filter, overwriteBatch, setOverwriteBatch,
    setSearch: (value: string) => { updateSearch(value); setPage(0); },
    setFilter: (value: FilterMode) => { updateFilter(value); setPage(0); },
    toggleExpanded: useCallback((id: string) => setExpandedIds(prev => toggleSong(prev, id)), []),
    toggleChecked: useCallback((id: string) => setCheckedIds(prev => toggleSong(prev, id)), []),
    collapseAll: () => setExpandedIds([]),
    selectAll: (checked: boolean) => setCheckedIds(checked ? filteredRows.map(row => row.id) : []),
  };
}
