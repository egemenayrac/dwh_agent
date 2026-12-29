# -*- coding: utf-8 -*-
"""hiz_olc.py - Üç cevaplı bir sohbette tek tıklamanın kaç saniye sürdüğünü ölçer.

Spyder'da F5 ile çalıştır. Uydurma veri kullanır: Oracle'a, LLM'e ve gerçek bilgi tabanına dokunmaz. Süre yalnızca
Python tarafıdır; tarayıcının ekranı çizmesi dahil değildir.
"""
import atexit
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [TESTS, os.path.dirname(TESTS)]

from streamlit.testing.v1 import AppTest  # noqa: E402

import ajan_core as core  # noqa: E402
import test_dwh_agent as t  # noqa: E402

HEDEF_SN = 1.0
SATIR, KOLON, CEVAP, TEKRAR = 5000, 20, 3, 5


def hazirla(app=os.path.join(os.path.dirname(TESTS), "ajan_app.py")):
    """CEVAP kadar soru sorulmuş, her cevabı SATIR x KOLON sonuç tutan bir uygulama döner."""
    klasor = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, klasor, ignore_errors=True)
    core.KB_PATH = os.path.join(klasor, "kb.sqlite")
    with sqlite3.connect(core.KB_PATH) as hedef:
        t._ambar().backup(hedef)
    conn, db = t._FakeOracle(), core.open_kb()
    conn.lite.execute(f"CREATE TABLE HIST.GENIS({', '.join(f'K{i}' for i in range(KOLON))})")
    conn.lite.executemany(f"INSERT INTO HIST.GENIS VALUES({','.join('?' * KOLON)})",
                          [[r * 1.37 + k if k % 2 else f"deger {r} {k}" for k in range(KOLON)] for r in range(SATIR)])
    core.save_verified(db, "Örnek soru", "SELECT COUNT(*) FROM HIST.GENIS")
    core.save_feedback(db, "Örnek soru", "SELECT 1 FROM DUAL")
    db.close()

    adimlar = iter([("sql_calistir", {"sql": "SELECT * FROM HIST.GENIS"}),
                    ("cevap_ver", {"cevap": "İstenen liste aşağıdaki tabloda.", "sorgu_no": 1})] * CEVAP)

    def llm(messages, tools=None, no_think=False):
        ad, args = next(adimlar)
        return {"content": "", "tool_calls": [{"id": "c", "function": {"name": ad, "arguments": t.json.dumps(args)}}]}
    core.llm_chat, core.log, core.get_api_key = llm, lambda sess, ctx: None, lambda: "x"
    core.onayli_bilgiler = lambda: ""

    at = AppTest.from_file(app, default_timeout=600)
    at.session_state["conn"] = conn
    at.run()
    for i in range(CEVAP):
        at.chat_input[0].set_value(f"Soru {i + 1}").run()
    assert not at.exception, at.exception
    durum = [(x["sess"].status, x["sess"].error) for x in at.session_state["turns"]]
    assert durum == [("done", None)] * CEVAP, durum
    return at


def olc(at):
    sureler = []
    for _ in range(TEKRAR):
        t0 = time.perf_counter()
        at.run()
        sureler.append(time.perf_counter() - t0)
    return sureler


if __name__ == "__main__":
    print(f"{CEVAP} cevaplı sohbet hazırlanıyor ({SATIR:,} satır x {KOLON} kolon)...")
    sureler = olc(hazirla(*sys.argv[1:2]))
    orta = statistics.median(sureler)
    print(f"Bir tıklama: {orta:.2f} sn (en uzun {max(sureler):.2f} sn). "
          f"Hedef en fazla {HEDEF_SN:.0f} sn: {'TUTTU' if orta <= HEDEF_SN else 'TUTMADI'}")
