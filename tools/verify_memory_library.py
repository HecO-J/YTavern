"""Offline, disposable two-year directory benchmark. No application database or model connection."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import platform
from statistics import quantiles
import tempfile
import socket
from contextlib import contextmanager
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.core.character_pack import CharacterPack
from backend.routes.memory import router
from backend.storage.db import TavernDB


def sample(conn, n):
    days = [(date(2024,1,1)+timedelta(days=i)).isoformat() for i in range(730)]
    def rows():
        for i in range(n):
            day=days[i%730]
            text = ("周末的散步，过桥后沿湖走。" if i%3 else "我想回家喝杯茶。") + ("小岛上的灯塔" if i%831==0 else "")
            if i%40==0:
                text += "雨后的石板路上留着落叶。" * 70
            yield str(i), text, text, day, i%13==0, day+"T12:00:00+00:00",day+"T12:00:00+00:00"
    conn.executemany("""INSERT INTO memory_items(id,character_id,category,durability,text_full,embed_text,
                       event_date,is_archived_dormant,created_at,updated_at,cue_tags_json)
                       VALUES(?,'sample','one_off_event','temporary_state',?,?,?,?,?,?,'["公园","朋友"]')""",rows())
    conn.executemany("""INSERT INTO core_profile_slots(id,character_id,slot_type,content,status,created_at,updated_at)
                    VALUES(?,'sample','reflection','喜欢散步','draft',?,?)""",
                    [(str(x), d,d) for x,d in enumerate(days[:50])])
    conn.executemany("""INSERT INTO open_promises(id,character_id,content,promise_type,trigger_at,status,created_at,updated_at)
                       VALUES(?,'sample','周末的约定','scheduled_event',?,'resolved',?,?)""",
                     [(str(x),d,d,d) for x,d in enumerate(days)])


@contextmanager
def offline():
    blocked=[]
    def loopback(fn):
        def guard(sock, address):
            if isinstance(address,tuple) and address[0] not in ("127.0.0.1","::1","localhost"):
                blocked.append(True)
                raise AssertionError("external connection attempted")
            return fn(sock,address)
        return guard
    with patch.object(socket.socket,"connect",loopback(socket.socket.connect)), \
            patch.object(socket.socket,"connect_ex",loopback(socket.socket.connect_ex)):
        yield
    assert not blocked, "unexpected external connection"


def run(n, repeats):
    with tempfile.TemporaryDirectory() as folder, offline():
        root=Path(folder)
        app=FastAPI()
        db=TavernDB(root/"temporary.db")
        app.state.rt=SimpleNamespace(db=db,active_pack=CharacterPack("sample",root/"pack","user",user_data_dir=root))
        app.include_router(router)
        with db.connect() as conn:
            sample(conn,n)
        out={"memory_items":n,"extra":780,"samples":repeats,"system":platform.platform(),"python":platform.python_version()}
        path="/api/memory/v2/library?character_id=sample"
        with TestClient(app) as client:
            for mode,term in (("first",""),("common","周末"),("rare","灯塔"),("none","没出现的关键词")):
                elapsed=[]
                for i in range(repeats+1):
                    start=perf_counter()
                    resp=client.post(path,json={"q":term})
                    elapsed.append(round(1000*(perf_counter()-start),1))
                    assert resp.status_code==200,resp.text[:150]
                    page=resp.json()
                    assert len(page["items"])==min(page["total"],50)
                    if not term:
                        assert page["counts"]["all"]==n+780
                    if mode=="none":
                        assert not page["total"]
                p95=round(quantiles(elapsed[1:],n=100,method="inclusive")[94],1)
                out[mode]={"first_ms":elapsed[0],"p95_ms":p95,"total":page["total"],"pass":p95<=(1000 if term else 500)}
                print(mode,out[mode],flush=True)
        return out


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--rows",type=int,default=100000)
    parser.add_argument("--samples",type=int,default=30)
    args=parser.parse_args()
    report=run(args.rows,args.samples)
    print(json.dumps(report,ensure_ascii=False))
    assert all(x["pass"] for x in report.values() if isinstance(x,dict)), "directory latency exceeded target"
