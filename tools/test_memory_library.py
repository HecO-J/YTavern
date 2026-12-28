"""Offline integration with the live API, real SQLite, a synthetic pack and no external calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest
from unittest.mock import patch
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.remote.auth import RemoteAccessMiddleware, RemoteAuthStore
from backend.remote.server import _RemoteListenerASGIWrapper
from backend.routes.memory import router
from backend.storage.db import TavernDB
from backend.storage.repositories.library_schema import has_library, library_revision
from backend.storage.repositories.sleep_repo import progress_held
from tools.living_memory_chat_cases import LivingMemoryChatFixture, SEED_TEXT
from tools.verify_memory_library import offline


class LibraryTests(LivingMemoryChatFixture,unittest.TestCase):
    root="/api/memory/v2"

    def setUp(self):
        self.enterContext(offline())
        super().setUp()
        self.client.app.include_router(router)
        # Reject even a deferred model job. No-op mocks alone would silently hide it.
        for target in ("backend.services.turn_runner.get_llm_adapter",
                       "backend.services.sleep_scheduler.get_llm_adapter",
                       "backend.services.sleep_scheduler.SleepScheduler._enqueue"):
            spy = self.enterContext(patch(target, side_effect=AssertionError("记忆管理不应发起模型任务")))
            self.addCleanup(spy.assert_not_called)

    def api(self,tail="",expected=200,client=None,**values):
        response=(client or self.client).post(self.root+"/library"+tail+"?character_id=coast",json=values)
        self.assertEqual(response.status_code,expected,response.text[:300])
        if expected==200:
            self.assertIn("no-store",response.headers["cache-control"])
        return response.json()

    def read(self,kind,rid,**kw):
        return self.api("/detail",kind=kind,id=rid,**kw)

    def create(self,kind,text,**values):
        return self.api("/change",action="create",kind=kind,id="",text=text,
                        request_id=uuid.uuid4().hex,version=self.api()["revision"],**values)["item"]

    def edit(self,entry,action,**values):
        values.setdefault("request_id",uuid.uuid4().hex)
        return self.api("/change",kind=entry["kind"],id=entry["id"],action=action,
                        version=entry["version"],**values)

    def test_update_filters_follow_the_viewer_but_event_dates_do_not_shift(self):
        for key,stamp in (("before","2025-05-20T15:59:59.999999+00:00"),
                          ("start","2025-05-20T16:00:00+00:00"),
                          ("next","2025-05-21T16:00:00+00:00")):
            self.add_live(id=key,event_date="2025-05-21")
            with self.db.connect() as conn:
                conn.execute("UPDATE memory_items SET updated_at=? WHERE id=?",(stamp,key))
        day = dict(kind="live",date_from="2025-05-21",date_to="2025-05-21")
        def matches(offset, **opts):
            page=self.api(**day,date_from_offset=offset,date_to_offset=offset,**opts)
            self.assertEqual(page["total"],page["counts"]["current"])
            return {row["id"] for row in page["items"]}
        self.assertEqual(matches(480), {"start"})
        self.assertEqual(matches(-420), {"next"})
        self.assertEqual(matches(480,view="timeline"), {"before","start","next"})
        self.api(**day,date_from_offset=1500,expected=422)

    def test_scope_catalog_cursor_and_keyword_search_are_complete(self):
        for i in range(13):
            self.add_live(id="memo"+str(i),text_full="咖啡 "+str(i),cue_tags_json='["散步"]')
        self.add_live(id="old",confidence="low_confidence")
        self.rt.memory_v2.save("memory_items","foreign",dict(text_full="咖啡",category="core_fact",durability="durable_trait"))
        rows=self.api(state="all",limit=3)
        self.assertEqual(rows["counts"]["pending"],1)
        self.assertEqual(rows["total"],15)
        seen=[]
        while True:
            seen.extend([item["id"] for item in rows["items"]])
            if not rows["next_cursor"]:
                break
            rows=self.api(state="all",limit=3,cursor=rows["next_cursor"])
        self.assertEqual(len(set(seen)),15)
        self.assertEqual(self.api(q="散步")["total"],13)
        page=self.api(limit=3,q="咖啡")
        self.edit(page["items"][0],"favorite")
        self.api(limit=3,q="咖啡",cursor=page["next_cursor"],expected=409)
        self.assertEqual(self.api(state="favorite")["total"],1)
        self.read("live","foreign",expected=404)
        self.assertEqual(self.client.post(self.root+"/library?character_id=wrong",json={}).status_code,409)

    def test_recent_actions_are_distinct_from_origin_and_passive_clock_changes(self):
        self.add_live(id="beacon")
        written=self.create("live","我记下的灯塔")
        self.assertTrue(written["created_at"])
        self.rt.memory_v2.save("rolling_context_state","coast",dict(primary_session_id=self.main,
            primary_branch_id="shore",recent_summary="自动小结"))
        def recent(group):
            return {row["id"] for row in self.api(view="recent",activity=group,state="all")["items"]}
        self.assertEqual(recent("automatic"),{"beacon","recent_summary"})
        self.assertEqual(recent("new"),{"beacon","recent_summary",written["id"]})
        summary=self.read("summary","recent_summary")["item"]
        changed=self.edit(summary,"edit",text="已核对的小结")["item"]
        self.rt.memory_v2.save("rolling_context_state","coast",dict(last_reflection_date="2030-01-01"))
        self.assertEqual(self.read("summary","recent_summary")["item"]["updated_at"],changed["updated_at"])
        self.assertEqual(recent("changed"),{"recent_summary"})
        self.assertEqual(recent("automatic"),{"beacon"})
        self.edit(written,"disable")
        self.assertEqual(recent("disabled"),{written["id"]})

    def test_compare_and_swap_two_devices_and_idempotent_ack(self):
        m=self.create("live","杯子是蓝色",cue_tags=["蓝色"])
        first=self.edit(m,"correct",text="杯子是白色",request_id="1"*32)
        self.assertEqual(first["item"]["cue_tags"],[])
        self.assertEqual(first["item"]["embed_text"],"杯子是白色")
        self.assertTrue(first["item"]["locked"])
        self.assertEqual(self.edit(m,"correct",text="杯子是白色",request_id="1"*32)["undo_id"],first["undo_id"])
        self.edit(m,"correct",text="另一个操作",request_id="1"*32,expected=409)
        body=dict(kind="live",id=m["id"],version=first["item"]["version"],action="correct")
        with ThreadPoolExecutor(max_workers=2) as pool:
            def change(text):
                return self.client.post(self.root+"/library/change?character_id=coast",
                    json=dict(body,text=text,request_id=uuid.uuid4().hex)).status_code
            self.assertEqual(sorted(pool.map(change,["红色","灰色"])),[200,409])
        self.assertEqual(len(self.read("live",m["id"])["history"]),2)
        self.assertEqual(self.client.patch(self.root+"/items/"+m["id"],json={"text_full":"旧页误写"}).status_code,409)

    def test_undo_is_per_entry_and_archiving_rejects_old_writes(self):
        m=self.create("live","室友喜欢喝咖啡")
        corrected=self.edit(m,"correct",scope="third_party",text="室友每天喝咖啡")
        book=self.create("slot","通常六点起床")
        other=self.edit(book,"edit",text="一般八点起床")
        self.edit(other["item"],"restore",history_id=other["undo_id"])
        self.assertEqual(self.read("slot",book["id"])["item"]["text"],book["text"])
        self.assertEqual(self.read("live",m["id"])["item"]["text"],"室友每天喝咖啡")
        off=self.edit(corrected["item"],"disable")
        self.assertEqual(self.api(state="disabled")["total"],1)
        self.assertFalse(self.api(q="咖啡")["total"])
        self.assertFalse(self.client.get(self.root+"/items",params={"q":"咖啡"}).json()["items"])
        self.edit(off["item"],"enable")
        self.assertEqual(self.api(q="咖啡")["total"],1)
        self.edit(off["item"],"delete",expected=409)

    def test_change_of_circumstances_preserves_past_but_deletion_never_promotes_it(self):
        a=self.create("live","以前喝咖啡",event_date="2024-09-22")
        b=self.edit(a,"evolve",text="改喝绿茶",event_date="2025-01-02")["item"]
        c=self.edit(b,"evolve",text="现在喝水",event_date="2026-03-15")["item"]
        self.assertEqual([r["id"] for r in self.api(view="timeline",kind="live",state="all")["items"]],
                         [c["id"],b["id"],a["id"]])
        self.edit(self.read("live",b["id"])["item"],"delete")
        self.assertEqual(self.rt.memory_v2.get("memory_items","coast",a["id"])["superseded_by"],c["id"])
        self.edit(c,"delete")
        self.assertEqual(self.api(kind="live")["total"],0)
        self.assertEqual(self.api(kind="live",state="history")["total"],1)
        self.assertEqual(self.api(q="绿茶",state="all")["total"],0)

    def test_evolution_undo_does_not_overwrite_a_later_edit(self):
        first=self.create("live","喜欢蓝色",locked=False)
        second=self.edit(first,"evolve",text="现在喜欢红色",importance=5)
        self.assertEqual(second["item"]["importance"],5)
        undo=self.edit(second["item"],"restore",history_id=second["undo_id"])
        self.assertEqual((undo["item"]["id"],undo["item"]["state"],undo["item"]["locked"]),
                         (first["id"],"current",False))
        self.assertEqual(self.api(state="disabled",q="红色")["total"],1)
        next_change=self.edit(undo["item"],"evolve",text="最近喜欢橙色")
        old=self.read("live",first["id"])["item"]
        self.edit(old,"correct",text="以前喜欢青色")
        self.edit(next_change["item"],"restore",history_id=next_change["undo_id"],expected=409)
        self.assertEqual(self.api(kind="live")["items"][0]["text"],"最近喜欢橙色")
        self.assertNotIn("喜欢蓝色",str(self.read("live",next_change["item"]["id"])["history"]))

    def test_seed_local_override_reset_and_pack_replacement(self):
        m=self.api(kind="seed")["items"][0]
        before=self.seed_file.read_bytes()
        mine=self.edit(m,"edit",text="我小时候看过风车")["item"]
        self.assertEqual(self.seed_file.read_bytes(),before)
        self.assertEqual(mine["original"],SEED_TEXT)
        self.assertEqual(self.api(q="风车")["total"],1)
        self.assertEqual(self.client.post(self.root+"/items/search",json={"q":"风车"}).json()["items"][0]["text_full"],mine["text"])
        raw=json.loads(before)
        raw[0]["text_full"]="包的新版"
        self.seed_file.write_text(json.dumps(raw),encoding="utf-8")
        self.edit(mine,"edit",text="过期页面",expected=409)
        conflict=self.read("seed",m["id"])["item"]
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["state"],"pending")
        self.assertEqual(conflict["text"],"包的新版")
        self.edit(conflict,"reset")
        self.assertFalse(self.read("seed",m["id"])["history"])

    def test_primary_scope_rechecked_on_summary_and_hot_cache(self):
        self.rt.memory_v2.save("rolling_context_state","coast",dict(primary_session_id=self.main,
            primary_branch_id="shore",recent_summary="旧小结",settled_summary="早一点的内容",extracted_summary="旧小结",
            last_settled_seq=1,last_extracted_seq=3,emotional_afterglow="温暖",afterglow_expires_at="2098-04-10T00:00:00+00:00"))
        self.compile(read_only=False)
        old=self.read("summary","recent_summary")["item"]
        new=self.edit(old,"edit",text="新的小结")
        self.assertTrue(progress_held(self.db,"coast"))
        self.assertEqual(self.api(state="disabled")["total"],2)
        stored=self.rt.memory_v2.get("rolling_context_state","coast","coast")
        self.assertEqual((stored["last_settled_seq"],stored["last_extracted_seq"]),(1,3))
        self.assertEqual(stored["settled_summary"],"早一点的内容")
        self.assertIn("新的小结",str(self.compile(read_only=True)[1].messages))
        undone=self.edit(new["item"],"restore",history_id=new["undo_id"])
        self.assertFalse(progress_held(self.db,"coast"))
        self.assertEqual(undone["item"]["text"],"旧小结")
        new=self.edit(undone["item"],"edit",text="第二次修正")
        sibling=self.read("summary","settled_summary")["item"]
        self.edit(sibling,"edit",text="独立修正的底稿")
        undone=self.edit(new["item"],"restore",history_id=new["undo_id"])
        self.assertEqual(self.read("summary","settled_summary")["item"]["text"],"独立修正的底稿")
        self.assertFalse(progress_held(self.db,"coast"))
        new=self.edit(undone["item"],"edit",text="核对后继续")
        for row in self.api(state="disabled")["items"]:
            self.edit(row,"enable")
        self.assertFalse(progress_held(self.db,"coast"))
        self.rt.memory_v2.switch_primary("coast",self.trial)
        self.read("summary","recent_summary",expected=404)
        self.assertIn(self.client.post(self.root+"/library/change?character_id=coast",json=dict(
            kind="summary",id="recent_summary",text="不准回写",version=new["item"]["version"],
            action="edit",request_id=uuid.uuid4().hex)).status_code,(404,409))

    def test_reminder_reschedule_completion_and_old_delivery(self):
        when=datetime.now(timezone.utc)+timedelta(days=1)
        m=self.create("promise","带伞",trigger_at=when.isoformat())
        self.edit(m,"edit",trigger_at="2027-01-02T18:30",expected=409)
        changed=self.edit(m,"edit",trigger_at=(when+timedelta(hours=1)).isoformat(),text="带雨衣")["item"]
        self.assertTrue(changed["on_primary"])
        self.assertEqual(len(self.rt.memory_v2.reminder_rows("coast")),1)
        paused=self.edit(changed,"disable")
        self.assertFalse(self.rt.memory_v2.reminder_rows("coast")[0]["on_primary"])
        changed=self.edit(paused["item"],"restore",history_id=paused["undo_id"])["item"]
        self.assertEqual(len(self.rt.memory_v2.reminder_rows("coast")),1)
        done=self.edit(changed,"complete")["item"]
        self.assertEqual(done["status"],"resolved")
        self.assertEqual(self.api(kind="promise")["total"],0)
        self.edit(changed,"complete",expected=409)

    def test_suggestions_allow_rejection_acceptance_and_no_unapproved_recall(self):
        m=self.create("live","我爱红茶")
        def suggest():
            with self.db.connect() as conn:
                text="我近来爱喝绿茶"
                payload=dict(text_full=text,subject_scope="user",cue_tags_json="[]")
                conn.execute("INSERT INTO memory_suggestions VALUES(?,?,?,?,?,?)",
                    ("coast","live",m["id"],text,json.dumps(payload),datetime.now(timezone.utc).isoformat()))
            return self.api(state="pending")["items"][0]
        first=suggest()
        self.assertFalse(self.api(q="绿茶")["total"])
        self.assertEqual(self.read("suggestion",first["id"])["related"][0]["id"],m["id"])
        self.edit(first,"reject")
        self.assertFalse(self.api(state="pending")["total"])
        self.assertEqual(self.read("live",m["id"])["item"]["text"],m["text"])
        result=self.edit(suggest(),"accept")
        self.assertEqual(result["item"]["text"],"我近来爱喝绿茶")
        self.assertFalse(self.api(state="pending")["total"])

    def test_chat_only_access_and_full_control_cannot_clear_records(self):
        root=self.seed_file.parent.parent
        store=RemoteAuthStore(root/"devices.json",root/"secrets.json")
        ticket=store.create_pairing_ticket()
        device,access=store.claim_pairing_ticket(ticket.pair_code,ticket.pair_secret,"手机","android","192.0.2.10")
        app=FastAPI()
        app.state.rt=self.rt
        app.include_router(router)
        app.add_middleware(RemoteAccessMiddleware,auth_store_getter=lambda:store)
        remote=self.enterContext(TestClient(_RemoteListenerASGIWrapper(app)))
        remote.headers["Authorization"]="Bearer "+access
        seed=self.api(kind="seed")["items"][0]
        self.edit(seed,"edit",text="不能通过冲突状态推断的个人版本")
        items=json.loads(self.seed_file.read_bytes())
        items[0]["text_full"]="角色包的新内容"
        self.seed_file.write_text(json.dumps(items),encoding="utf-8")
        self.assertTrue(self.read("seed",seed["id"])["item"]["conflict"])
        limited=self.read("seed",seed["id"],client=remote)["item"]
        self.assertFalse(limited["conflict"] or limited["original"])
        self.assertEqual(limited["state"],"current")
        self.assertEqual(self.api(client=remote,view="recent",state="all")["total"],0)
        self.rt.memory_v2.save("rolling_context_state","coast",dict(primary_session_id=self.main,
            primary_branch_id="shore",recent_summary="仅管理可见"))
        self.read("summary","recent_summary",client=remote,expected=404)
        original=self.create("live","一项手动内容")
        row=self.edit(original,"correct",text="已修改的内容")["item"]
        readonly=self.read("live",row["id"],client=remote)
        self.assertEqual((readonly["evidence"],readonly["history"],readonly["item"]["actions"]),([],[],[]))
        self.assertNotIn(original["text"],str(readonly))
        self.edit(row,"disable",client=remote,expected=403)
        self.edit(row,"disable")
        self.assertEqual(self.api(client=remote,state="disabled")["total"],0)
        self.read("live",row["id"],client=remote,expected=404)
        for url in ("/items","/items/"+row["id"]+"/history"):
            self.assertNotIn(row["text"],remote.get(self.root+url).text)
        store.set_permission(device.id,"full_control")
        full=self.read("live",row["id"],client=remote)["item"]
        self.assertNotIn("delete",full["actions"])
        self.edit(full,"delete",client=remote,expected=403)
        self.assertEqual(remote.delete(self.root+"/items/"+row["id"]).status_code,403)
        self.assertEqual(remote.post(self.root+"/migrate_legacy",json={"mode":"fresh_start"}).status_code,403)
        self.edit(full,"enable",client=remote)
        self.assertEqual(self.api(kind="live")["total"],1)

    def test_old_snapshot_upgrade_failed_restore_and_rebooted_browser(self):
        m=self.create("live","保留的正文")
        manager=self.rt.sleep_scheduler.backups
        snapshot=manager.create_manual()
        with closing(sqlite3.connect(snapshot)) as conn, conn:
            conn.execute("DROP TABLE memory_edits")
        prior=self.edit(m,"correct",text="新内容")["item"]
        self.rt.restore_memory_backup(snapshot.name)
        with self.db.connect() as conn:
            self.assertTrue(has_library(conn))
        self.assertEqual(self.read("live",m["id"])["item"]["text"],m["text"])
        self.edit(m,"correct",text="备份前的旧草稿",expected=409)
        self.edit(prior,"delete",expected=409)
        fresh=self.read("live",m["id"])["item"]
        with patch.object(self.db.maintenance,"library_instance",uuid.uuid4().hex):
            self.edit(fresh,"disable",expected=409)
        broken=manager.create_manual()
        with closing(sqlite3.connect(broken)) as conn, conn:
            conn.execute("DROP TABLE memory_control")
            conn.execute("CREATE TABLE memory_control(incomplete TEXT)")
        with self.assertRaises(ValueError):
            self.rt.restore_memory_backup(broken.name)
        self.assertEqual(self.read("live",m["id"])["item"]["text"],m["text"])
        TavernDB(self.db.db_path)

    def test_delete_purges_versions_indexes_and_rejected_sources(self):
        m=self.create("live","水彩画")
        m=self.edit(m,"correct",text="油画")["item"]
        for i in range(13):
            m=self.edit(m,"correct",text="油画"+str(i))["item"]
        self.assertEqual(len(self.read("live",m["id"])["history"]),10)
        self.edit(m,"delete")
        self.read("live",m["id"],expected=404)
        with self.db.connect() as conn:
            self.assertGreater(library_revision(conn,"coast"),0)
            for table,column in (("memory_items","id"),("memory_items_fts","memory_id"),("memory_vectors","memory_id"),
                                 ("memory_control","record_id"),("memory_edits","record_id"),
                                 ("memory_guards","record_id"),("memory_suggestions","record_id"),
                                 ("memory_activity","record_id")):
                self.assertFalse(conn.execute(f"SELECT 1 FROM {table} WHERE {column}=?",(m["id"],)).fetchone(),table)

    def test_active_quote_can_be_verified_and_never_follows_an_edit(self):
        user,_=self.send("我喜欢旧城区的灯塔。")
        with self.db.connect() as conn:
            swipe=conn.execute("SELECT id FROM swipes WHERE message_id=?",(user,)).fetchone()[0]
        live=self.create("live","旧城区的灯塔",message_id=user,swipe_id=swipe)
        slot=self.rt.memory_v2.save("core_profile_slots","coast",dict(slot_type="hard_fact",content="喜欢灯塔",
            evidence_refs_json=json.dumps([live["id"]])))
        self.assertEqual(self.read("live",live["id"])["evidence"][0]["text"],"我喜欢旧城区的灯塔。")
        self.assertEqual(len(self.read("slot",slot["id"])["evidence"]),1)
        restated=self.create("live","改写的印象",message_id=user,swipe_id=swipe)
        self.assertFalse(self.read("live",restated["id"])["evidence"])
        self.rt.messages.patch_message(user,is_hidden=True)
        self.assertFalse(self.read("slot",slot["id"])["evidence"])
        self.rt.messages.patch_message(user,is_hidden=False)
        self.edit(live,"correct",text="我喜欢的是海边")
        self.assertFalse(self.read("live",live["id"])["evidence"])
        self.assertFalse(self.read("slot",slot["id"])["evidence"])

    def test_failed_save_rolls_back_and_switched_branch_has_no_quote(self):
        m=self.create("live","初稿")
        with patch("backend.storage.repositories.library_edits._journal",side_effect=ValueError("模拟存储异常")):
            self.edit(m,"correct",text="不应存在",expected=409)
        self.assertEqual(self.read("live",m["id"])["item"]["text"],"初稿")
        self.assertEqual(self.api(q="不应存在")["total"],0)
        self.api("/change",kind="live",id="",version=self.api()["revision"],action="create",text="不存在的原话",
                 request_id=uuid.uuid4().hex,message_id="gone",swipe_id="gone",expected=409)
