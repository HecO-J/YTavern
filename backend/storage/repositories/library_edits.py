"""One transaction owns the decision, revision history, eligibility and indexing."""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone

from backend.core.config_defaults import BRIDGE_SUMMARY_CHARS
from backend.memory.memory_guard import remember_guard
from .library_schema import bump_library, delete_owned, digest, forget_record, seed_hash, set_control, note_action
from .memory_library import Library, TABLES, SUMMARY, TTL, _snapshot, clock, control, text_of
from .memory_v2_repo import MemoryV2Repository, validate_protected_profile
from .sleep_repo import source_digest


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _date_stamp(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None, "时间需要包含时区")
    offset = dt.utcoffset().total_seconds()
    if offset % 60 or abs(offset) > 14 * 3600:
        return dt.astimezone(timezone.utc)
    return dt


def _legacy_stamp(value):
    try:
        return _date_stamp(value)
    except (ValueError, OverflowError, TypeError):
        return None


def normalize_promise_times(conn, character_id=None):
    """Repair legacy ISO forms that SQLite cannot compare. Never guess a missing zone."""
    for field in ("trigger_at", "expires_at"):
        rows = conn.execute(f"""SELECT id,{field} FROM open_promises
                               WHERE {field}<>'' AND julianday({field}) IS NULL
                                 AND (? IS NULL OR character_id=?)""", (character_id, character_id)).fetchall()
        for rid, value in rows:
            stamp = _legacy_stamp(value)
            if stamp is not None:
                conn.execute(f"UPDATE open_promises SET {field}=? WHERE id=?", (stamp.isoformat(), rid))


def reminder(values, prior):
    fields = {k:values[k] for k in ("trigger_at","expires_at","promise_type") if k in values}
    if "promise_type" in fields:
        require(fields["promise_type"] in ("scheduled_event","care_followup"),"提醒类型无效")
    when = fields.get("trigger_at",prior.get("trigger_at",""))
    end = fields.get("expires_at",prior.get("expires_at",""))
    try:
        new_time = _date_stamp(when)
        if "trigger_at" in fields or new_time.isoformat() != when:
            fields["trigger_at"] = new_time.isoformat()
        # Only a valid, explicit replacement can repair a damaged legacy date.
        if not prior or ("trigger_at" in values and new_time != _legacy_stamp(prior.get("trigger_at"))):
            require(new_time > datetime.now(timezone.utc),"请设置将来的提醒时间")
            fields.update(status="pending",notified_count=0,last_notified_at="")
        if end:
            expiry = _date_stamp(end)
            require(expiry>new_time,"结束时间必须晚于提醒时间")
            if "expires_at" in fields or expiry.isoformat() != end:
                fields["expires_at"] = expiry.isoformat()
    except (ValueError,OverflowError,TypeError) as e:
        raise ValueError("请检查提醒时间、结束时间和时区，改期请使用将来的时间") from e
    return fields


def _verified_source(lib,values):
    if not (values.get("message_id") or values.get("swipe_id")):
        return {}
    row=lib.conn.execute("""SELECT m.id,m.seq,m.role,m.created_at,w.id AS swipe_id,w.display_text,
               w.raw_content,w.attachments_json FROM messages m JOIN swipes w ON w.message_id=m.id
               AND w.swipe_index=m.active_swipe_index WHERE m.session_id=? AND m.branch_id=?
               AND m.id=? AND w.id=? AND m.is_hidden=0 AND m.role IN ('user','assistant')""",
            (lib.sid,lib.branch,values.get("message_id"),values.get("swipe_id"))).fetchone()
    require(row and row["display_text"],"当前主陪伴对话中无法核对这条原话，请重新选择")
    if values.get("text","").strip() not in row["display_text"]:
        return {}  # A paraphrase is the user's assertion, not a verbatim citation.
    ref = dict(message_id=row["id"],date=row["created_at"][:10],
               origin_digest=source_digest(lib.char,lib.sid,lib.branch,row))
    return {"evidence_refs_json":json.dumps([ref]),"source_date":ref["date"]}


def _live_fields(values,old):
    fields={key:values[key] for key in ("category","importance","durability","topic_cluster","confidence","embed_text")
            if key in values and values[key] != ""}
    if values.get("scope"):
        fields["subject_scope"]=values["scope"]
    if "cue_tags" in values:
        fields["cue_tags_json"]=json.dumps(values["cue_tags"],ensure_ascii=False)
    if "text" in values:
        fields["text_full"]=values["text"]
        if old and old["text_full"]!=fields["text_full"]:
            # A client which posts the complete form must not preserve stale search terms.
            if fields.get("embed_text")==old["embed_text"]:
                fields.pop("embed_text")
            if fields.get("topic_cluster")==old["topic_cluster"] or "topic_cluster" not in fields:
                fields["topic_cluster"]="general"
            if "cue_tags" not in values or json.loads(old["cue_tags_json"])==values["cue_tags"]:
                fields["cue_tags_json"]="[]"
    if "event_date" in values:
        day=values["event_date"]
        try:
            parsed=date.fromisoformat(day) if day else None
        except ValueError as e:
            raise ValueError("事件日期无效") from e
        fields.update(event_date=parsed.isoformat() if parsed else None,event_year=parsed.year if parsed else None)
    return fields


def _save(lib,kind,rid,fields,*,new=False):
    return MemoryV2Repository.save_in(lib.conn,TABLES[kind],lib.char,dict(fields,id=rid),edit_existing=not new)[0]


def _checkpoints(lib):
    """Record only the identity and hold state of each dependent progress checkpoint."""
    state = _snapshot(lib.conn, lib.char)
    result = {}
    for name in SUMMARY[1:]:
        if state.get(name):
            rule = control(lib.conn, lib.char, "summary", name)
            result[name] = dict(stamp=digest([state[name], rule]), body=digest(state[name]),
                                disabled=rule.get("disabled", 0))
    return result


def _capture(lib,kind,rid,row):
    rule=control(lib.conn,lib.char,kind,rid)
    state=dict(text=rule.get("override_text") or text_of(kind,row),rule=rule)
    if kind in TABLES:
        keys = {
            "live": ("text_full","embed_text","category","importance","durability","subject_scope","topic_cluster",
                     "confidence","user_locked","cue_tags_json","event_date","event_year","is_archived_dormant"),
            "slot": ("slot_type","status","content","user_locked"),
            "promise": ("content","trigger_at","expires_at","status","promise_type","last_notified_at","notified_count")
        }
        state["fields"]={k:row[k] for k in keys[kind]}
    elif kind=="seed":
        state["pack_version"]=seed_hash(row)
    elif kind in ("summary","glow"):
        state.update(progress=row["progress"],timeline=[lib.sid,lib.branch])
        if rid=="recent_summary":
            state["checkpoints"] = _checkpoints(lib)
    return state


def _journal(lib,kind,rid,action,before):
    c=lib.conn
    key=(lib.char,kind,rid)
    undo_id=uuid.uuid4().hex
    if "checkpoints" in before:
        after = _checkpoints(lib)
        before["checkpoints"] = {
            name: dict(old, expected=after[name]["stamp"])
            for name, old in before["checkpoints"].items()
            if name in after and old["stamp"] != after[name]["stamp"]
        }
    c.execute("INSERT INTO memory_edits VALUES(?,?,?,?,?,?,?)",
              (*key,undo_id,action,clock(),json.dumps(before,ensure_ascii=False)))
    # Keep the most recent wake outside the ten visible undo slots. Its original
    # created_at anchors the grace period, even after unrelated edits.
    c.execute("""WITH entries AS (
                   SELECT id,kind,created_at,before_json FROM memory_edits
                   WHERE character_id=? AND kind=? AND record_id=?
               )
               DELETE FROM memory_edits WHERE character_id=? AND kind=? AND record_id=?
               AND id NOT IN (SELECT id FROM entries ORDER BY created_at DESC,id DESC LIMIT 10)
               AND id NOT IN (SELECT id FROM entries WHERE kind='live'
                              AND json_extract(before_json,'$.restored_dormant')=1
                              AND julianday(created_at)>julianday('now','-14 days')
                              ORDER BY created_at DESC,id DESC LIMIT 1)""", (*key,*key))
    return undo_id


def _bridge(lib,kind,rid,row,text,*,restore=None):
    require(text and len(text)<=(100 if kind=="glow" else BRIDGE_SUMMARY_CHARS),"内容过长或为空，请缩短后重试")
    state=lib.rolling
    require(lib.sid and state["primary_session_id"] in ("",lib.sid)
            and state["primary_branch_id"] in ("",lib.branch),"主陪伴已切换，请刷新")
    fields={rid:text}
    if rid=="recent_summary" and restore is not None:
        # Never overwrite a checkpoint reviewed independently after the original change.
        for name, current in _checkpoints(lib).items():
            previous = restore.get(name)
            if not previous or previous["expected"] != current["stamp"]:
                continue
            if previous["body"] != current["body"] and previous["body"] == digest(text):
                fields[name] = text
            if current["disabled"] != previous["disabled"]:
                set_control(lib.conn,lib.char,"summary",name,clock(),disabled=previous["disabled"])
    elif rid=="recent_summary" and text!=row["content"]:
        # Different progress checkpoints may summarize different turns. Never copy the newer
        # wording backwards across those boundaries or advance the message cursor.
        for name in SUMMARY[1:]:
            if not state[name]:
                continue
            if state[name]==row["content"] and state["last_settled_seq"]==state["last_extracted_seq"]:
                fields[name]=text
            else:
                set_control(lib.conn,lib.char,"summary",name,clock(),disabled=1)
    lib.conn.execute("UPDATE rolling_context_state SET "+",".join(f"{k}=?" for k in fields)
                     +",updated_at=? WHERE character_id=?",(*fields.values(),clock(),lib.char))


def _restore(lib,kind,rid,row,hid):
    past=lib.conn.execute(f"""SELECT before_json FROM memory_edits WHERE character_id=? AND kind=? AND record_id=?
                          AND id=? AND {TTL}""",(lib.char,kind,rid,hid)).fetchone()
    require(past,"这个版本已过期，请刷新后重试")
    saved=json.loads(past["before_json"])
    if kind in ("summary","glow"):
        require(saved["timeline"]==[lib.sid,lib.branch] and saved["progress"]==row["progress"],
                "对话已经继续整理，请手动核对后修正最新小结")
        _bridge(lib,kind,rid,row,saved["text"],restore=saved.get("checkpoints", {}))
    elif kind=="seed":
        require(saved["pack_version"]==seed_hash(row),"角色自带记忆已更新，请核对新原文后再修改")
    else:
        fields=saved["fields"]
        if kind=="promise":
            require(row["last_notified_at"]==fields["last_notified_at"],"这条提醒的送达状态已变化，请手动核对")
            for key in ("trigger_at", "expires_at"):
                if fields[key]:
                    fields[key] = _date_stamp(fields[key]).isoformat()
            if fields["status"]=="pending" and _date_stamp(fields["trigger_at"])<=datetime.now(timezone.utc):
                fields["status"]="expired"
        if kind=="slot" and row["content"]!=fields["content"]:
            fields.update(evidence_refs_json="[]",evidence_dates_json="[]",evidence_count=1)
        _save(lib,kind,rid,fields)
    prev=saved["rule"]
    defaults=dict(disabled=0,favorite=0,manual=0,original_hash="",override_text="")
    return {k:prev.get(k,v) for k,v in defaults.items()}


def _create(lib,kind,values):
    require(kind in TABLES and values.get("text"),"请填写要记下的内容")
    rid=uuid.uuid4().hex
    if kind=="live":
        fields={"category":"background_fact","durability":"durable_trait","user_locked":int(values.get("locked",True)),
                **_live_fields(values,{}),**_verified_source(lib,values)}
    elif kind=="slot":
        fields=dict(content=values["text"],slot_type=values.get("slot_type","hard_fact"),
                    status="active",user_locked=int(values.get("locked",True)))
    else:
        require(lib.sid,"请先选择主陪伴对话")
        fields={"session_id":lib.sid,"content":values["text"],"promise_type":"scheduled_event",**reminder(values,{})}
    _save(lib,kind,rid,fields,new=True)
    set_control(lib.conn,lib.char,kind,rid,clock(),manual=1)
    return rid


def _edit(lib,kind,rid,action,row,values):
    changed={}
    text=values.get("text")
    if action in ("favorite","unfavorite"):
        return dict(favorite=int(action=="favorite"))
    if action in ("disable","enable"):
        if action=="enable" and kind=="live" and row["is_archived_dormant"]:
            _save(lib,kind,rid,{"is_archived_dormant":0})
        if action=="enable" and kind=="promise" and row["status"]=="pending" and (
                _date_stamp(row["trigger_at"])<=datetime.now(timezone.utc)):
            _save(lib,kind,rid,{"status":"expired"})
        return dict(disabled=int(action=="disable"))
    if action=="restore":
        return _restore(lib,kind,rid,row,values.get("history_id",""))
    if kind=="seed":
        require(text and not row.get("missing"),"请核对角色自带的内容")
        return dict(override_text=text,original_hash=seed_hash(row),manual=1)
    if kind in ("summary","glow"):
        _bridge(lib,kind,rid,row,text)
        return dict(disabled=0,manual=1)
    if action in ("lock","unlock"):
        changed["user_locked"]=int(action=="lock")
    elif action=="confirm":
        changed={"status":"active"} if kind=="slot" else {"confidence":"confirmed"}
    elif action=="complete":
        changed["status"]="resolved"
    else:
        if kind=="live":
            changed=_live_fields(values,row)
        else:
            if text:
                changed["content"]=text
            if kind=="slot":
                if values.get("slot_type"):
                    changed["slot_type"]=values["slot_type"]
                if text and text!=row["content"]:
                    changed.update(evidence_refs_json="[]",evidence_dates_json="[]",evidence_count=1)
            if kind=="promise":
                changed.update(reminder(values,row))
        if kind!="promise":
            changed["user_locked"]=int(values.get("locked",True))
    require(changed,"没有可保存的修改")
    _save(lib,kind,rid,changed)
    return dict(manual=1) if action in ("correct","edit","accept") else {}


def _evolve(lib,row,values):
    require(values.get("text") and values["text"]!=row["text_full"],"请填写变化后的情况")
    require(not row["superseded_by"],"情况已经更新，请重新打开")
    fresh={"scope":row["subject_scope"],"category":row["category"],"topic_cluster":row["topic_cluster"],
           "durability":row["durability"],"importance":row["importance"],**values}
    if fresh.get("embed_text")==row["embed_text"]:
        fresh.pop("embed_text")
    new=_create(lib,"live",fresh)
    _save(lib,"live",row["id"],dict(superseded_by=new,user_locked=1))
    set_control(lib.conn,lib.char,"live",row["id"],clock(),historical=1)
    return new


def _undo_evolution(lib, rid, row, saved):
    previous = saved["predecessor"]
    require(saved["successor"]==lib.evolution_stamp(rid)
            and not row["superseded_by"] and saved["original"]==lib.evolution_stamp(previous)
            and lib.raw("live",previous)["superseded_by"]==rid,
            "变化前后的记录已有修改，请分别核对")
    # Keep both statements. Only an explicit undo may make the predecessor current.
    _save(lib,"live",previous,dict(superseded_by=None,user_locked=saved["locked"]))
    set_control(lib.conn,lib.char,"live",previous,clock(),historical=0)
    set_control(lib.conn,lib.char,"live",rid,clock(),disabled=1)
    note_action(lib.conn,lib.char,"live",rid,"disable")
    return "live",previous,"",row


def _suggestion(lib,row,action,values):
    kind,rid=row["kind"],row["record_id"]
    proposal=json.loads(row["payload_json"])
    remember_guard(lib.conn,lib.char,kind,dict(proposal,id=rid))
    lib.conn.execute("DELETE FROM memory_suggestions WHERE character_id=? AND kind=? AND record_id=?",
                     (lib.char,kind,rid))
    if action=="reject":
        return kind,rid,"reject",{}
    payload=dict(text=values.get("text") or row["content"])
    if kind=="promise":
        payload.update({k:proposal[k] for k in ("trigger_at","expires_at","promise_type") if k in proposal})
    if kind=="live" and proposal.get("subject_scope"):
        payload["scope"]=proposal["subject_scope"]
    return kind,rid,("evolve" if action=="evolve" else "edit"),payload


def _operate(lib,values):
    kind,rid,action=values["kind"],values["id"],values["action"]
    c,char=lib.conn,lib.char
    if action=="create":
        require(not rid and values["version"]==lib.revision,"列表已变化，请刷新后核对新增内容")
        return kind,_create(lib,kind,values),"",None
    entry=lib.entry(kind,rid)
    require(entry["version"]==values["version"],"内容已被修改或主线已切换，请刷新后核对差异")
    require(action in entry["actions"],"当前记录不支持这个操作或设备没有权限")
    row=lib.raw(kind,rid)
    if kind=="suggestion":
        kind,rid,action,values=_suggestion(lib,row,action,values)
        if action=="reject":
            return kind,rid,"",None
        row=lib.raw(kind,rid)
        require(action in lib.entry(kind,rid)["actions"],"原记忆的状态已经改变，请先核对")
    if action=="delete":
        require(lib.access=="local" and kind in TABLES,"请在本机删除")
        require(delete_owned(c,char,TABLES[kind],rid),"记录已经移除")
        return kind,rid,"",None
    if action=="reset":
        # Explicit removal of private seed text erases its private history too.
        rule=control(c,char,kind,rid)
        forget_record(c,char,kind,rid)
        if not row.get("missing") and (rule.get("disabled") or rule.get("favorite")):
            set_control(c,char,kind,rid,clock(),disabled=rule["disabled"],favorite=rule["favorite"])
        return kind,rid,"",None
    if action=="promote":
        return "slot",_create(lib,"slot",dict(text=row["text_full"],slot_type="hard_fact")),"",row
    if action in ("correct","edit","evolve","disable","restore","complete"):
        remember_guard(c,char,kind,row)
        c.execute("DELETE FROM memory_suggestions WHERE character_id=? AND kind=? AND record_id=?", (char,kind,rid))
    if action=="evolve":
        successor = _evolve(lib,row,values)
        prior = dict(predecessor=rid, locked=row["user_locked"], original=lib.evolution_stamp(rid),
                     successor=lib.evolution_stamp(successor))
        return kind,successor,_journal(lib,kind,successor,action,prior),row
    if action=="restore" and kind=="live":
        link=c.execute(f"""SELECT before_json FROM memory_edits WHERE character_id=? AND kind='live'
                       AND action='evolve' AND record_id=? AND id=? AND {TTL}""",
                       (char,rid,values.get("history_id",""))).fetchone()
        if link:
            return _undo_evolution(lib,rid,row,json.loads(link[0]))
    before=_capture(lib,kind,rid,row)
    if kind=="live" and row["is_archived_dormant"] and action in ("enable","restore"):
        # Use the existing journal's created_at as the wake time. Source dates and
        # automatic recall statistics must continue to describe the original event.
        before["restored_dormant"]=True
    flags=_edit(lib,kind,rid,action,row,values)
    set_control(c,char,kind,rid,clock(),**flags)
    if kind=="slot":
        validate_protected_profile(c,char)
    return kind,rid,_journal(lib,kind,rid,action,before),row


def _result(lib,kind,rid,undo_id,prior,message):
    try:
        item=lib.entry(kind,rid)
    except KeyError:
        item=None
    related=[]
    if prior and item:
        related=lib.related(kind,rid,prior)
    if any(e["state"]=="disabled" and e["kind"]=="summary" and e["id"]!="recent_summary" for e in related):
        message+=" 有不同进度的旧小结待核对，修改或启用后才能继续整理。"
    return dict(item=item,revision=lib.revision,related=related,undo_id=undo_id,message=message)


def change(lib:Library,values):
    c,char=lib.conn,lib.char
    token=values["request_id"]
    args=(char,token)
    receipt=c.execute("SELECT * FROM library_receipts WHERE character_id=? AND request_id=?",args).fetchone()
    stamp=digest([lib.scope,values])
    if receipt:
        require(receipt["input_stamp"]==stamp,"同一次请求的内容发生变化，请刷新后核对")
        result=_result(lib,receipt["kind"],receipt["record_id"],receipt["undo_id"],None,"上次操作已保存。")
        require((result["item"] or {}).get("version","")==receipt["result_stamp"],"上次已保存，之后内容有变化，请刷新")
        return result,False
    c.execute(f"DELETE FROM memory_edits WHERE character_id=? AND NOT ({TTL})",(char,))
    c.execute("DELETE FROM library_receipts WHERE character_id=? AND created_at<unixepoch()-604800",(char,))
    kind,rid,undo_id,prior=_operate(lib,values)
    if values["action"] not in ("delete","reset"):
        note_action(c,char,kind,rid,values["action"])
    bump_library(c,char)
    lib.refresh()
    message={
        "delete":"已删除这条记录及其本地修订，原话、其他记录和历史备份仍可能保留相关内容。",
        "disable":"已停用这条记录。其他来源和原话仍会保留。",
        "enable":"已恢复使用，过期的提醒不会补发。",
        "correct":"已修正这条记忆，其他记录与原话保持原样。",
        "evolve":"已记录变化，原来的情况保留为过去。",
        "restore":"已恢复这条记录的所选版本，其他记录未改动。",
        "reset":"已移除个人版本，保留角色包原件。",
        "reject":"已保留原有内容。",
        "promote":"已添加到核心档案，请核对原记忆。",
        "create":"已记下。",
    }.get(values["action"],"已保存。")
    if values["action"]=="restore" and values["id"]!=rid:
        message="已撤销这次变化，恢复原记录。新增的那条保留在已停用中。"
    result=_result(lib,kind,rid,undo_id,prior,message)
    c.execute("""INSERT INTO library_receipts
              (character_id,request_id,input_stamp,kind,record_id,result_stamp,undo_id) VALUES(?,?,?,?,?,?,?)""",
              (*args,stamp,kind,rid,(result["item"] or {}).get("version",""),undo_id))
    return result,True
