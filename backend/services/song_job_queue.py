"""Revision-aware song scheduling. The manager holds its lock during every queue mutation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import chain
from typing import Callable, TypedDict

from backend.services import song_store


class JobStatus(TypedDict):
    runtime_installed: bool
    runtime_device: str | None
    engines: list[str]
    upgrade_available: bool
    dereverb_installed: bool
    lyrics_installed: bool
    asr_model: str
    aligner_model: str
    active_song_id: str
    active_stage: str
    active_engine: str
    active_detail: str
    progress: int
    queue: list[str]
    batch_total: int
    batch_completed: int
    batch_succeeded: int
    batch_failed: int
    tts_paused_for_gpu: bool
    error: str


class BatchSnapshot(TypedDict):
    queued: int
    skipped: int
    status: JobStatus


@dataclass
class _SepJob:
    character: str
    song: str
    stage: str  # "separate" | "dereverb" | "transcribe" | "align"
    revision: object
    engine: str = "auto"
    prefer_cpu: bool = False
    overwrite: bool = False
    protect_manual: bool = True
    pause_tts_for_gpu: bool | None = None
    audio_source: str = "auto"  # "auto" | "vocal" | "full"
    on_published: Callable[[str, str], None] | None = None

    def current_revision(self) -> object:
        if self.stage in ("transcribe", "align"):
            return song_store.lyrics_revision(self.character, self.song)
        return song_store.audio_revision(self.character, self.song)


@dataclass(frozen=True)
class JobOptions:
    prefer_cpu: bool
    pause_tts_for_gpu: bool | None
    engine: str = "auto"
    overwrite: bool = False
    protect_manual: bool = True
    audio_source: str = "auto"
    on_published: Callable[[str, str], None] | None = None

    def build(self, character: str, song: str, stage: str, revision: object) -> _SepJob:
        job = _SepJob(character, song, stage, revision, prefer_cpu=self.prefer_cpu,
                      pause_tts_for_gpu=self.pause_tts_for_gpu, on_published=self.on_published)
        if stage in ("separate", "dereverb"):
            job.engine = "dereverb" if stage == "dereverb" else self.engine
            job.overwrite = self.overwrite
            job.protect_manual = self.protect_manual
        else:
            job.audio_source = self.audio_source
        return job

    def can_separate(self, entry: dict) -> bool:
        if entry["kind"] != "song":
            return False
        if entry["vocal_audio"] and not self.overwrite:
            return False
        if entry.get("vocal_source") == "manual" and self.protect_manual:
            return False
        return True

    def stages(self, action: str, entry: dict) -> list[str]:
        if action == "separate":
            return ["separate"] if self.can_separate(entry) else []
        if action == "dereverb":
            if entry.get("vocal_audio") and (self.overwrite or not entry.get("vocal_dereverbed")):
                return ["dereverb"]
            return []

        has_raw = bool(entry.get("lrc_file") or entry["plain_draft"])
        if action == "transcribe":
            return ["transcribe", "align"] if self.overwrite or not has_raw else []
        if action == "align":
            return ["align"] if has_raw else []

        stages = ["separate"] if self.can_separate(entry) else []
        if not has_raw:
            stages.append("transcribe")
        # Drafts supersede previous word timings even when a timed LRC still exists.
        if entry["plain_draft"] or entry.get("lyrics_mode") != "word" or self.overwrite or not has_raw:
            stages.append("align")
        return stages


class SongJobQueue:
    def __init__(self):
        self.pending: deque[_SepJob] = deque()
        self.errors: dict[str, str] = {}
        self._batch_total: dict[str, int] = {}
        self._batch_completed: dict[str, int] = {}
        self._succeeded: dict[str, int] = {}
        self._failed: dict[str, int] = {}

    def snapshot(self, character: str, info: dict, linfo: dict, active: _SepJob | None,
                 engine: str, detail: str, progress: int, tts_paused: bool) -> JobStatus:
        if active and active.character != character:
            active = None
        queued = [job.song for job in self.pending if job.character == character]
        has_work = bool(active or queued)
        return {
            "runtime_installed": bool(info["installed"]),
            "runtime_device": info["device"],
            "engines": list(info["engines"]),
            "upgrade_available": bool(info["upgrade_available"]),
            "dereverb_installed": bool(info.get("dereverb_installed", False)),
            "lyrics_installed": bool(linfo["installed"]),
            "asr_model": linfo["asr_model"],
            "aligner_model": linfo["aligner_model"],
            "active_song_id": active.song if active else "",
            "active_stage": active.stage if active else "",
            "active_engine": engine if active else "",
            "active_detail": detail if active else "",
            "progress": progress if active else 0,
            "queue": queued,
            "batch_total": self._batch_total.get(character, 0) if has_work else 0,
            "batch_completed": self._batch_completed.get(character, 0) if has_work else 0,
            "batch_succeeded": self._succeeded.get(character, 0),
            "batch_failed": self._failed.get(character, 0),
            "tts_paused_for_gpu": tts_paused,
            "error": self.errors.get(character, ""),
        }

    def contains(self, active: _SepJob | None, character: str, song: str, stage: str, revision: object) -> bool:
        def matches(job: _SepJob) -> bool:
            return (job.character == character and job.song == song and job.stage == stage
                    and job.revision is revision)
        return (active is not None and matches(active)) or any(map(matches, self.pending))

    def append(self, character: str, jobs: list[_SepJob]) -> None:
        if jobs:
            if self._batch_completed.get(character, 0) >= self._batch_total.get(character, 0):
                self._batch_completed[character] = self._batch_total[character] = 0
                self._succeeded[character] = self._failed[character] = 0
                self.errors.pop(character, None)
            self.pending.extend(jobs)
            self._batch_total[character] = self._batch_total.get(character, 0) + len(jobs)

    def _occupied(self, active: _SepJob | None, character: str) -> set[tuple[str, str, object]]:
        occupied = set()
        for job in chain((active,), self.pending):
            if job is not None and job.character == character:
                self._reserve(occupied, job.song, job.stage, job.revision)
        return occupied

    @staticmethod
    def _reserve(occupied: set, song: str, stage: str, revision: object) -> bool:
        key = song, stage, revision
        if key in occupied:
            return False
        if stage == "transcribe":
            # Only a later alignment can consume this transcription's output.
            occupied.discard((song, "align", revision))
        occupied.add(key)
        return True

    def enqueue_lyrics(self, active: _SepJob | None, character: str, song: str, stages: list[str],
                       revision: object, options: JobOptions) -> bool:
        if not stages or revision is not song_store.lyrics_revision(character, song):
            return False
        occupied = self._occupied(active, character)
        self.append(character, [options.build(character, song, stage, revision) for stage in stages
                                if self._reserve(occupied, song, stage, revision)])
        # Every requested stage is now queued or already reserved for this revision.
        return True

    def enqueue_batch(self, active: _SepJob | None, character: str, ids: list[str],
                      inputs: dict[str, song_store.SongJobInput], action: str, options: JobOptions) -> tuple[int, int]:
        # Group by stage to minimize model reloads. Revisions are opaque identity tokens.
        stages: dict[str, list[_SepJob]] = {"separate": [], "dereverb": [], "transcribe": [], "align": []}
        occupied = self._occupied(active, character)
        skipped = 0
        for sid in ids:
            source = inputs.get(sid)
            added = False
            if source:
                for stage in options.stages(action, source.entry):
                    revision = source.audio_revision if stage in ("separate", "dereverb") else source.lyrics_revision
                    if not self._reserve(occupied, sid, stage, revision):
                        continue
                    stages[stage].append(options.build(character, sid, stage, revision))
                    added = True
            if not added:
                skipped += 1
        jobs = [job for group in stages.values() for job in group]
        self.append(character, jobs)
        return len(jobs), skipped

    def complete(self, character: str, *, succeeded: bool | None = None) -> None:
        self._batch_completed[character] = self._batch_completed.get(character, 0) + 1
        if succeeded is not None:
            counts = self._succeeded if succeeded else self._failed
            counts[character] = counts.get(character, 0) + 1

    def cancel(self, character: str, song: str | None = None, *, active: bool = False,
               failed_transcription: _SepJob | None = None) -> None:
        def remove(job: _SepJob) -> bool:
            if job.character != character or (song is not None and job.song != song):
                return False
            return failed_transcription is None or (
                job.stage == "align" and job.revision is failed_transcription.revision
            )

        before = len(self.pending)
        self.pending = deque(job for job in self.pending if not remove(job))
        removed = before - len(self.pending) + int(active)
        if song is None:
            self._batch_total.pop(character, None)
            self._batch_completed.pop(character, None)
        elif removed and character in self._batch_total:
            self._batch_total[character] = max(
                self._batch_completed.get(character, 0), self._batch_total[character] - removed,
            )
