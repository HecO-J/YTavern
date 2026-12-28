"""Read the current character's editable library from a single SQLite snapshot.

Only page keys cross the SQLite/Python boundary for large tables. Quotes are rechecked on detail.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json

from backend.memory.seed_memory import read_seed_items
from .library_schema import digest, seed_hash
from .memory_item_views import _visible_evidence
from .promise_delivery import PRIMARY_PROMISE_OWNER

TABLES = {"live":"memory_items", "slot":"core_profile_slots", "promise":"open_promises"}
SUMMARY = ("recent_summary", "settled_summary", "extracted_summary")
GLOW = "emotional_afterglow"
STATES = ("current","disabled","pending","history","dormant")
TTL = "julianday(created_at) >= julianday('now','-90 days')"


def clock():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def library_transaction(db, *, write):
    """Keep the page and its counts, or a checked edit, in a single snapshot."""
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn


def hidden_record_ids(db, character, kind):
    with db.connect() as conn:
        return {row[0] for row in conn.execute(
            """SELECT record_id FROM memory_control
               WHERE character_id=? AND kind=? AND (disabled=1 OR historical=2)""", (character, kind))}


def primary(conn, char):
    row = conn.execute("""SELECT id,active_branch_id FROM sessions WHERE character_id=?
                AND is_primary_companion=1 AND is_test_session=0 AND library_state='active'""", (char,)).fetchone()
    return tuple(row) if row else ("","")


def control(conn, char, kind, rid):
    row = conn.execute("SELECT * FROM memory_control WHERE character_id=? AND kind=? AND record_id=?",
                       (char,kind,rid)).fetchone()
    return dict(row) if row else {}


def text_of(kind, row):
    return row.get("text_full" if kind in ("live","seed") else "content", "")


def _snapshot(conn, char):
    row = conn.execute("SELECT * FROM rolling_context_state WHERE character_id=?", (char,)).fetchone()
    return dict(row) if row else {}


def _age(row):
    return row.get("event_date") or str(row.get("event_year") or "")


def _state(kind, row, rule, now):
    if rule.get("disabled"):
        return "disabled"
    if kind == "suggestion" or row.get("conflict"):
        return "pending"
    if rule.get("historical") or row.get("superseded_by") or row.get("status") in ("superseded","resolved","expired"):
        return "history"
    if kind == "summary" and row["id"] != "recent_summary":
        return "history"
    if kind in ("glow","promise") and row.get("expires_at"):
        try:
            if datetime.fromisoformat(row["expires_at"]).astimezone() <= datetime.fromisoformat(now):
                return "history"
        except ValueError:
            return "history"
    if row.get("is_archived_dormant"):
        return "dormant"
    if row.get("status") == "draft" or row.get("confidence") == "low_confidence":
        return "pending"
    return "current"


class Library:
    def __init__(self, conn, db, pack, access):
        self.conn, self.pack, self.char, self.access = conn, pack, pack.id, access
        self.manager = access in ("full_control","local")
        self.sid, self.branch = primary(conn,pack.id)
        self.params = {"character":pack.id,"session":self.sid,"branch":self.branch,"now":clock()}
        self.seeds = {s["id"]:s for s in read_seed_items(pack)}
        self.rolling = _snapshot(conn, self.char)
        self.scope = (db.maintenance.library_instance,db.maintenance.restore_revision,self.char,
                      self.sid,self.branch,self.rolling.get("fresh_started_at",""))
        self.refresh()

    def refresh(self):
        row = self.conn.execute("SELECT generation FROM library_clock WHERE character_id=?",(self.char,)).fetchone()
        self.revision = digest([self.scope,row[0] if row else 0,
                                [seed_hash(s) for s in self.seeds.values()]])
        self.rolling = _snapshot(self.conn, self.char)

    def raw(self, kind, rid):
        if kind == "seed":
            row = self.seeds.get(rid)
            rule = control(self.conn,self.char,kind,rid)
            if not row:
                if not self.manager or not rule.get("original_hash"):
                    raise KeyError(rid)
                return {"id":rid,"text_full":rule["override_text"],"conflict":True,"missing":True}
            return dict(row, conflict=bool(self.manager and rule.get("original_hash")
                                           and seed_hash(row)!=rule["original_hash"]))
        if kind in ("summary","glow"):
            if rid not in (SUMMARY if kind=="summary" else (GLOW,)) or not self.rolling.get(rid):
                raise KeyError(rid)
            if (not self.sid or (self.rolling.get("primary_session_id") or self.sid)!=self.sid
                    or (self.rolling.get("primary_branch_id") or self.branch)!=self.branch
                    or not self.manager):
                raise KeyError(rid)
            s = self.rolling
            return dict(id=rid,content=s[rid],updated_at=s["updated_at"],expires_at=s["afterglow_expires_at"]
                        if kind=="glow" else "",progress=[s["last_settled_seq"],s["last_extracted_seq"]])
        if kind == "suggestion":
            family, _, key = rid.partition(":")
            if not self.manager or family not in TABLES:
                raise KeyError(rid)
            row = self.conn.execute("""SELECT * FROM memory_suggestions
                WHERE character_id=? AND kind=? AND record_id=?""",(self.char,family,key)).fetchone()
            if row:
                return dict(row,id=rid)
            raise KeyError(rid)
        if kind not in TABLES:
            raise KeyError(rid)
        args = {**self.params,"id":rid}
        cols = "*, " + PRIMARY_PROMISE_OWNER + " AS on_primary" if kind=="promise" else "*"
        live = " AND source_type='live'" if kind=="live" else ""
        row = self.conn.execute(f"SELECT {cols} FROM {TABLES[kind]} WHERE character_id=:character AND id=:id"+live,
                                args).fetchone()
        if row is None:
            raise KeyError(rid)
        return dict(row)

    def actions(self, kind, row, rule, state):
        if not self.manager:
            return []
        if kind == "suggestion":
            return ["accept","reject"] + (["evolve"] if row["kind"]=="live" else [])
        if kind=="seed" and row.get("missing"):
            return ["reset"] if self.access=="local" else []
        opts = ["unfavorite" if rule.get("favorite") else "favorite"]
        opts.append("enable" if state=="disabled" else "disable")
        if kind in TABLES and self.access=="local":
            opts.append("delete")
        if kind=="seed":
            if rule.get("original_hash") and self.access=="local":
                opts.append("reset")
            return opts + ["edit","restore"]
        if kind in ("glow","summary"):
            return opts+["edit","restore"]
        if kind=="promise":
            if row["status"] not in ("resolved","expired") and row["on_primary"]:
                opts.extend(["edit","complete","restore"])
            elif row["status"]=="resolved":
                opts.append("restore")
            return opts
        if rule.get("historical")==2:
            return [x for x in opts if x=="delete"]
        opts += ["restore","unlock" if row["user_locked"] else "lock"]
        if kind=="slot":
            return opts + ["edit"] + (["confirm"] if row["status"]=="draft" else [])
        if row.get("is_archived_dormant"):
            opts.append("enable")
        if row.get("confidence")=="low_confidence":
            opts.append("confirm")
        if state=="current":
            opts.extend(["evolve","promote"])
        return list(dict.fromkeys(opts + ["correct","edit"]))

    def entry(self,kind,rid):
        row = self.raw(kind,rid)
        rule = control(self.conn,self.char,kind,rid)
        state = _state(kind,row,rule,self.params["now"])
        if not self.manager and (rule.get("historical")==2 or rule.get("disabled")):
            raise KeyError(rid)
        if not self.manager:
            rule = {}
        text = text_of(kind,row)
        original = ""
        if kind=="seed" and self.manager and rule.get("override_text"):
            if row.get("conflict"):
                original = rule["override_text"]
            else:
                original, text = text, rule["override_text"]
                row = dict(row,cue_tags_json="[]",embed_text=text,event_date=None,event_year=None,topic_cluster="")
        # Frequency and cooldown changes are not edits.
        values = {k:v for k,v in row.items() if k not in ("last_recalled_at","cooldown_until_turn","recall_count","stability_days")
                  and (kind not in ("live","summary","glow") or k!="updated_at")}
        if kind=="suggestion":
            values["owner_version"]=self.entry(row["kind"],row["record_id"])["version"]
        activity=self.conn.execute("SELECT action,stamp FROM memory_activity WHERE character_id=? AND kind=? AND record_id=?",
                                  (self.char,kind,rid)).fetchone()
        stamp = digest([self.scope,kind,rid,values,rule])
        manual = self.manager and (rule.get("manual") or activity and activity[0] in ("create","edit"))
        if kind in ("summary","glow") and activity:
            row = dict(row,updated_at=activity["stamp"])
            if activity["action"].startswith("auto_"):
                manual = False
        source = "seed" if kind=="seed" else "manual" if manual else (
            "auto" if kind in ("summary","glow","suggestion") or row.get("source_msg_id")
            or row.get("evidence_refs_json","[]")!="[]" else "unknown")
        info = dict(id=rid,kind=kind,text=text,scope=row.get("subject_scope","unknown"),source=source,state=state,
                    last_action=activity[0] if self.manager and activity else "",
                    created_at=row.get("created_at",""),version=stamp,updated_at=max(row.get("updated_at",""),rule.get("updated_at","")),
                    event_date=row.get("event_date") or "",event_year=row.get("event_year"),
                    favorite=bool(rule.get("favorite") and self.manager),locked=bool(row.get("user_locked")),
                    actions=self.actions(kind,row,rule,state),status=row.get("status",""),
                    trigger_at=row.get("trigger_at",""),expires_at=row.get("expires_at",""),
                    original=original,category=row.get("category",""),slot_type=row.get("slot_type",""),
                    promise_type=row.get("promise_type",""),conflict=bool(row.get("conflict")),
                    on_primary=bool(row.get("on_primary",True)),cue_tags=json.loads(row.get("cue_tags_json","[]")),
                    subject_kind=row.get("kind",""),missing=bool(row.get("missing")))
        if self.manager:
            for key in ("confidence","durability","importance","topic_cluster","embed_text"):
                if key in row:
                    info[key] = row[key]
        elif kind=="seed":
            info["conflict"]=False
        return info

    def _small(self):
        # The file-backed seed pack and four continuity fields have no SQLite source table.
        ids = [("seed",rid) for rid in self.seeds]
        if self.manager:
            ids.extend(("seed",r[0]) for r in self.conn.execute("""SELECT record_id FROM memory_control
                  WHERE character_id=? AND kind='seed' AND original_hash<>''""",(self.char,)) if r[0] not in self.seeds)
        if self.sid and (self.rolling.get("primary_session_id") or self.sid)==self.sid and (
                self.rolling.get("primary_branch_id") or self.branch)==self.branch:
            for rid in (*SUMMARY,GLOW) if self.manager else ():
                if self.rolling.get(rid):
                    ids.append(("glow" if rid==GLOW else "summary",rid))
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS small_library"
                          "(kind,id,content,scope,source,stage,stamp,day,favorite)")
        self.conn.execute("DELETE FROM small_library")
        def rows():
            for kind,rid in ids:
                try:
                    entry = self.entry(kind,rid)
                except KeyError:
                    continue
                yield (kind,rid,entry["text"]+" "+" ".join(entry["cue_tags"]),entry["scope"],entry["source"],
                       entry["state"],entry["updated_at"],_age(entry),entry["favorite"])
        self.conn.executemany("INSERT INTO small_library VALUES(?,?,?,?,?,?,?,?,?)",rows())

    def search(self, params):
        self._small()
        q = params.get("q","").strip().casefold()
        folded = q != q.upper() or not q.isascii() and not all("\u4e00" <= c <= "\u9fff" for c in q)
        if folded:
            self.conn.create_function("library_fold",1,str.casefold,deterministic=True)
        sources = ["SELECT * FROM small_library"]
        args = {**self.params, "q":q}
        for kind,table in TABLES.items():
            if params.get("kind") and params["kind"] != kind:
                continue
            body = "m.content"
            scope = "'unknown'"
            origin = "m.source_msg_id<>''" if kind=="promise" else "m.evidence_refs_json<>'[]'"
            day = "''"
            if kind=="live":
                body = "m.text_full || ' ' || m.cue_tags_json" if q else "''"
                scope = "m.subject_scope"
                day = "COALESCE(NULLIF(m.event_date,''),CAST(m.event_year AS TEXT),'')"
                stage = """WHEN m.superseded_by IS NOT NULL THEN 'history'
                    WHEN m.is_archived_dormant THEN 'dormant' WHEN m.confidence='low_confidence' THEN 'pending'"""
            elif kind=="slot":
                stage = "WHEN m.status='draft' THEN 'pending' WHEN m.status='superseded' THEN 'history'"
            else:
                stage = """WHEN m.status IN ('resolved','expired') OR
                    julianday(m.expires_at)<=julianday(:now) THEN 'history'"""
            filters = ["m.character_id=:character"]
            if kind=="live":
                filters.append("m.source_type='live'")
            if not self.manager:
                filters.append("COALESCE(c.disabled,0)=0 AND COALESCE(c.historical,0)<>2")
            if not params.get("scope"):
                scope="'unknown'"
            if not params.get("source"):
                origin="0"
            if params.get("view")!="timeline":
                day="''"
            if not q:
                body="''"
            source_table=table+" m"+(" INDEXED BY memory_catalog_cover" if kind=="live" and not
                                    (q or params.get("source") or params.get("scope") or params.get("view")=="timeline") else "")
            stamp = "MAX(m.updated_at,COALESCE(c.updated_at,''))" if self.manager else "m.updated_at"
            manual = "0"
            if self.manager and params.get("source"):
                manual = f"""(c.manual OR EXISTS (SELECT 1 FROM memory_activity a
                        WHERE a.character_id=m.character_id AND a.kind='{kind}' AND a.record_id=m.id
                        AND a.action IN ('create','edit')))"""
            sources.append(f"""SELECT '{kind}',m.id,{body},{scope},
                CASE WHEN {manual} THEN 'manual' WHEN {origin} THEN 'auto' ELSE 'unknown' END,
                CASE WHEN c.disabled THEN 'disabled' WHEN c.historical THEN 'history' {stage} ELSE 'current' END,
                {stamp},{day},COALESCE(c.favorite,0)
                FROM {source_table} LEFT JOIN memory_control c ON c.character_id=m.character_id
                AND c.kind='{kind}' AND c.record_id=m.id WHERE {' AND '.join(filters)}""")
        if self.manager:
            sources.append("""SELECT 'suggestion',kind||':'||record_id,content,'unknown','auto','pending',updated_at,'',0
                               FROM memory_suggestions WHERE character_id=:character""")
        clauses = []
        if q:
            clauses.append("instr(library_fold(content),:q)>0" if folded else "instr(content,:q)>0")
        for key,field in (("kind","kind"),("scope","scope"),("source","source")):
            if params.get(key):
                clauses.append(f"{field}=:{key}")
                args[key] = params[key]
        view = params.get("view","list")
        for key,relation in (("date_from",">="),("date_to","<=")):
            if params.get(key):
                if view=="timeline":
                    clauses.append(f"length(day)=10 AND day{relation}:{key}")
                else:
                    # Each boundary has its own UTC offset (DST). Older clients
                    # use this computer's time zone. Truncate fractional seconds
                    # on UTC stamps before SQLite can round 23:59:59.999999 up.
                    offset = params.get(key+"_offset")
                    args[key+"_zone"] = "localtime" if offset is None else f"{offset:+d} minutes"
                    stamp_sql = """CASE WHEN substr(stamp,-6)='+00:00' OR substr(stamp,-1)='Z'
                                    THEN substr(stamp,1,19) ELSE stamp END"""
                    clauses.append(f"date({stamp_sql},:{key}_zone){relation}:{key}")
                args[key]=params[key]
        if view=="recent" and not self.manager:
            clauses.append("0")
        elif view=="recent":
            actions = {
                "new": ("create","auto_create","promote"),
                "changed": ("correct","edit","accept","evolve","auto_edit","restore"),
                "disabled": ("disable",),
                "automatic": ("auto_create","auto_edit"),
            }
            group = params.get("activity")
            check = ""
            if group:
                check = " AND mc.action IN (SELECT value FROM json_each(:actions))"
                args["actions"] = json.dumps(actions[group])
            if not group or group=="automatic":
                extra = " OR kind='suggestion'"
            else:
                extra = ""
            clauses.append(f"""EXISTS (SELECT 1 FROM memory_activity mc WHERE mc.character_id=:character
                            AND mc.kind=entries.kind AND mc.record_id=entries.id{check}){extra}""")
        if view=="timeline":
            clauses.append("kind IN ('live','seed')")
        query = ("WITH entries AS ("+" UNION ALL ".join(sources)+") ")
        where = " WHERE "+" AND ".join("("+v+")" for v in clauses) if clauses else " WHERE 1"
        groups = {s:0 for s in (*STATES,"all","favorite")}
        for name,count,favorites in self.conn.execute(query+"""SELECT stage,COUNT(*),SUM(favorite)
                           FROM entries"""+where+" GROUP BY stage",args):
            groups[name]=count
            groups["all"]+=count
            if self.manager:
                groups["favorite"]+=favorites
        state=params.get("state","current")
        if state=="favorite":
            where+=" AND favorite=1" if self.manager else " AND 0"
        elif state!="all":
            where+=" AND stage=:stage"
            args["stage"]=state
        offset = 0
        cursor = params.get("cursor")
        fingerprint = digest([self.revision,self.access,{k:v for k,v in params.items() if k!="cursor"}])
        if cursor:
            sig,_,page = cursor.partition(".")
            if sig!=fingerprint or not page.isdecimal() or len(page)>10:
                raise ValueError("列表已变化，请刷新后继续查看")
            offset=int(page)
        order="day DESC," if view=="timeline" else ""
        args.update(size=params.get("limit",50),offset=offset)
        keys=self.conn.execute(query+"SELECT kind,id FROM entries"+where+
                               f" ORDER BY {order}stamp DESC,kind,id LIMIT :size OFFSET :offset",args).fetchall()
        items=[self.entry(kind,rid) for kind,rid in keys]
        end=offset+len(items)
        return dict(items=items,total=groups[state],counts=groups,revision=self.revision,
                    next_cursor=f"{fingerprint}.{end}" if items and end<groups[state] else "",
                    primary_session_id=self.sid,primary_branch_id=self.branch)

    def evolution_stamp(self, rid):
        # Stable across restarts and passive recalls. Scope and restore generation are
        # independently validated by the write request.
        row = self.raw("live",rid)
        content = {k:v for k,v in row.items() if k not in
                   ("updated_at","last_recalled_at","cooldown_until_turn","recall_count","stability_days")}
        return digest([content,control(self.conn,self.char,"live",rid)])

    def history(self,kind,rid):
        if not self.manager:
            return []
        rows = self.conn.execute(f"""SELECT * FROM memory_edits WHERE character_id=? AND kind=? AND record_id=?
                AND {TTL} ORDER BY created_at DESC,id DESC LIMIT 10""",(self.char,kind,rid))
        result=[]
        for row in rows:
            old=json.loads(row["before_json"])
            if row["action"]=="evolve":
                # A link is not a copy. An erased or independently changed predecessor
                # must never be restorable through its successor's version history.
                try:
                    if (old["original"]!=self.evolution_stamp(old["predecessor"])
                            or old["successor"]!=self.evolution_stamp(rid)):
                        continue
                    old["text"]=self.raw("live",old["predecessor"])["text_full"]
                except KeyError:
                    continue
            result.append(dict(id=row["id"],text=old["text"],action=row["action"],created_at=row["created_at"],
                               restorable=True))
        return result

    def related(self,kind,rid,raw,prior=""):
        if not self.manager:
            return []
        linked=[]
        def add(family,key):
            if key and (family,key)!=(kind,rid) and (family,key) not in linked:
                linked.append((family,key))
        if kind=="suggestion":
            add(raw["kind"],raw["record_id"])
        if kind=="live":
            add("live",raw.get("superseded_by"))
            for row in self.conn.execute("""SELECT id FROM memory_items WHERE character_id=? AND source_type='live'
                    AND superseded_by=? LIMIT 8""",(self.char,rid)):
                add("live",row[0])
        if kind=="summary":
            for name in SUMMARY:
                if self.rolling.get(name) and (self.rolling[name]!=raw["content"] or
                        control(self.conn,self.char,"summary",name).get("disabled")):
                    add("summary",name)
        # A match is a lead, never permission to rewrite a second record.
        needle=prior or text_of(kind,raw)
        if needle and len(needle)>1:
            import re
            words=[needle.strip("。，！？. ")]
            words.extend(t for t in json.loads(raw.get("cue_tags_json","[]")) if len(t)>1)
            words.extend(w for w in re.split(r"[\s，。！、,；]+|喜欢|不喝|喝|每天|不再|记得|爱吃",needle) if 2<=len(w)<=12)
            words=list(dict.fromkeys(t for t in words if t))[:5]
            for name in (*SUMMARY,GLOW):
                if any(w in self.rolling.get(name,"") for w in words):
                    add("glow" if name==GLOW else "summary",name)
            for family,table in (("promise","open_promises"),("slot","core_profile_slots"),("live","memory_items")):
                if not words:
                    break
                col="text_full" if family=="live" else "content"
                where=" OR ".join(f"instr({col},?)" for _ in words)
                extra=" AND source_type='live'" if family=="live" else ""
                for r in self.conn.execute(f"SELECT id FROM {table} WHERE character_id=? AND ({where}) {extra} LIMIT 5",
                                           (self.char,*words)):
                    add(family,r[0])
            refs=[r.get("message_id") for r in json.loads(raw.get("evidence_refs_json","[]")) if isinstance(r,dict)]
            if refs:
                for row in self.conn.execute("""SELECT DISTINCT m.id FROM memory_items m,json_each(m.evidence_refs_json) r
                    WHERE m.character_id=? AND m.source_type='live' AND m.evidence_refs_json<>'[]'
                    AND json_extract(CASE WHEN r.type='object' THEN r.value ELSE '{}' END,'$.message_id') IN (SELECT value FROM json_each(?)) LIMIT 6""",
                                             (self.char,json.dumps(refs))):
                    add("live",row[0])
        results=[]
        for family,key in linked[:16]:
            try:
                results.append(self.entry(family,key))
            except KeyError:
                pass
        return results

    def detail(self,kind,rid):
        entry=self.entry(kind,rid)
        raw=self.raw(kind,rid)
        evidence=[]
        if self.manager and self.sid and kind in ("live","slot","suggestion"):
            if kind=="suggestion":
                raw_with_refs=json.loads(raw["payload_json"])
            else:
                raw_with_refs=raw
            if raw_with_refs.get("evidence_refs_json"):
                if kind=="slot" or kind=="suggestion" and raw["kind"]=="slot":
                    # Core facts cite live entry IDs. Only the original verified excerpts
                    # can be surfaced, never the live text itself as a user quotation.
                    refs = []
                    for key in json.loads(raw_with_refs["evidence_refs_json"]):
                        if not isinstance(key,str):
                            continue
                        try:
                            live = self.raw("live", key)
                        except KeyError:
                            continue
                        rule = control(self.conn,self.char,"live",key)
                        if rule.get("disabled") or rule.get("historical") or live.get("superseded_by"):
                            continue
                        refs.extend(json.loads(live["evidence_refs_json"]))
                    raw_with_refs = {"evidence_refs_json":json.dumps(refs)}
                evidence=_visible_evidence(self.conn,raw_with_refs,self.char,self.sid,self.branch)
        history=self.history(kind,rid)
        return dict(item=entry,history=history,evidence=evidence,revision=self.revision,
                    related=self.related(kind,rid,raw,history[0]["text"] if history else ""))
