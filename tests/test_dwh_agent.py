# -*- coding: utf-8 -*-
"""dwh_agent çekirdek birim ve regresyon testleri (Oracle ve LLM olmadan yerel çalışır)."""
import io
import json
import os
import sqlite3
import sys

import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ajan_core as core  # noqa: E402
import kb_annotate  # noqa: E402
import kb_builder as kb  # noqa: E402
import kb_profile  # noqa: E402


def _make_test_db():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript(kb.SCHEMA_SQL)
    db.executescript(kb_profile.PROFILE_SQL)
    db.executescript(kb_annotate.CARD_SQL)
    db.execute("CREATE VIEW IF NOT EXISTS v_usage AS SELECT owner, table_name, COUNT(*) AS n_files FROM snippet_tables GROUP BY owner, table_name")
    core.init_db(db)
    return db


def test_kb_profile_skips_sensitive_columns_before_low_high_decode(monkeypatch):
    db = _make_test_db()
    db.executemany(
        "INSERT INTO columns(owner, table_name, column_id, column_name, data_type) VALUES(?,?,?,?,?)",
        [
            ("RISK", "CUSTOMERS", 1, "TCKN", "NUMBER"),
            ("RISK", "CUSTOMERS", 2, "VKN", "NUMBER"),
            ("RISK", "CUSTOMERS", 3, "DOGUM_TARIHI", "DATE"),
            ("RISK", "CUSTOMERS", 4, "DPD_DAYS", "NUMBER"),
        ],
    )
    # Oracle NUMBER RAW encoding for 100 -> b"\xc2\x02", 0 -> b"\x80"
    fake_stats = [
        ("TCKN", 1000, b"\xc2\x02", b"\xc2\x02", "NONE"),
        ("VKN", 1000, b"\xc2\x02", b"\xc2\x02", "NONE"),
        ("DOGUM_TARIHI", 1000, bytes([119, 190, 1, 1, 1, 1, 1]), bytes([120, 100, 12, 31, 1, 1, 1]), "NONE"),
        ("DPD_DAYS", 10, b"\x80", b"\xc2\x02", "NONE"),
    ]
    monkeypatch.setattr(kb, "fetch", lambda conn, sql, params=None: fake_stats)

    kb_profile.profile_table(None, db, "RISK", "CUSTOMERS")
    cols = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT column_name, low, high FROM col_profile WHERE owner='RISK' AND table_name='CUSTOMERS'")}
    assert "TCKN" not in cols
    assert "VKN" not in cols
    assert "DOGUM_TARIHI" not in cols
    assert cols["DPD_DAYS"] == ("0", "100")


def test_kb_annotate_reads_api_key_from_env_and_file(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_annotate, "LLM_API_KEY", "")
    key_file = tmp_path / "ibthink_anahtar.txt"
    key_file.write_text("Bearer dosya-anahtari\n", encoding="utf-8")
    monkeypatch.setattr(kb_annotate, "KEY_FILE", str(key_file))
    monkeypatch.delenv("IBTHINK_API_KEY", raising=False)

    assert kb_annotate.get_api_key() == "dosya-anahtari"

    monkeypatch.setenv("IBTHINK_API_KEY", "Bearer ortam-anahtari")
    assert kb_annotate.get_api_key() == "ortam-anahtari"


def test_bilgi_ara_turkish_case_insensitive_and_use_verified_flag():
    db = _make_test_db()
    db.execute(
        "INSERT INTO objects(owner, name, type, comments, personal) VALUES(?,?,?,?,?)",
        ("DWH", "SUBE_OZET", "TABLE", "Şube bazlı Yakın İzleme ve müşteri gecikme özeti", 0),
    )
    db.execute(
        "INSERT INTO table_cards(owner, table_name, input_hash, card, status, created_at) VALUES(?,?,?,?,?,?)",
        ("DWH", "SUBE_OZET", "h1", json.dumps({"ozet": "Şube ve Müşteri İzleme tablosu", "satir_seviyesi": "Şube"}, ensure_ascii=False), "ok", "2026-11-19"),
    )
    db.execute(
        "INSERT INTO families(owner, family, n_tables, first_table, last_table) VALUES(?,?,?,?,?)",
        ("DWH", "IZLEME_{DONEM}", 3, "IZLEME_202601", "IZLEME_202603"),
    )
    core.save_verified(db, "Şube bazlı izleme adedi nedir?", "SELECT COUNT(*) FROM DWH.SUBE_OZET", "izleme")

    ctx_normal = core.Ctx(db, conn=None, use_verified=True)
    out = ctx_normal.bilgi_ara(["şube", "İzleme", "MÜŞTERİ"])
    assert "DWH.SUBE_OZET" in out
    assert "DWH.IZLEME_{DONEM}" in out
    assert "EKİBİN ONAYLADIĞI SORGULAR" in out

    ctx_eval = core.Ctx(db, conn=None, use_verified=False)
    out_eval = ctx_eval.bilgi_ara(["şube", "İzleme"])
    assert "DWH.SUBE_OZET" in out_eval
    assert "EKİBİN ONAYLADIĞI SORGULAR" not in out_eval


def test_feedback_and_verified_excel_export():
    db = _make_test_db()
    core.save_verified(db, "NPL sayısı nedir?", "SELECT COUNT(*) FROM DWH.LOANS", "gecikme")
    core.save_feedback(db, "Yanlış soru", "SELECT 1 FROM DUAL", sonuc="yanlis", notlar="Yanlış tablo seçildi")

    neg = core.list_feedback(db, sonuc="yanlis")
    assert len(neg) == 1
    assert neg.iloc[0]["notlar"] == "Yanlış tablo seçildi"

    xls_bytes, count = core.export_verified_excel(db)
    assert count == 1
    exported = pd.read_excel(io.BytesIO(xls_bytes))
    assert list(exported.columns) == ["soru", "dogru_sql", "kategori"]
    assert exported.iloc[0]["dogru_sql"] == "SELECT COUNT(*) FROM DWH.LOANS"


def test_evaluate_row_limit_parity_above_show_rows(monkeypatch):
    db = _make_test_db()
    total_rows = core.SHOW_ROWS + 250  # 5250 > SHOW_ROWS(5000)

    def fake_fetch_df(conn, sql, max_rows):
        n = min(total_rows, max_rows)
        return pd.DataFrame({"ID": list(range(n))}), total_rows > max_rows

    def fake_run(sess, ctx, on_step=None, auto_approve=False):
        sql = "SELECT ID FROM DWH.BIG_TABLE"
        df, more = fake_fetch_df(ctx.conn, sql, core.SHOW_ROWS)
        ctx.last_df, ctx.last_sql, ctx.last_more = df, sql, more
        sess.result = {"cevap": "Sonuç hazır.", "sql": sql, "varsayimlar": ""}
        sess.status = "done"
        return "done"

    monkeypatch.setattr(core, "fetch_df", fake_fetch_df)
    monkeypatch.setattr(core, "run", fake_run)

    _, res = core.evaluate(db, conn=object(), rows=[("Büyük tablo", "SELECT ID FROM DWH.BIG_TABLE", "test")])
    assert res.iloc[0]["sonuc"] == "DOĞRU"
    assert res.iloc[0]["f1"] == 1.0


def test_kb_builder_sqlglot_and_regex_fallback():
    sql = """
    WITH aktif AS (
        SELECT c.cust_id, l.loan_id
        FROM risk.customers c
        JOIN risk.loans l ON c.cust_id = l.cust_id
    )
    SELECT a.cust_id, b.col_amt
    FROM aktif a
    LEFT JOIN dwh.collaterals b ON a.loan_id = b.loan_id
    """
    kind, target, refs, joins = kb.analyze(sql)
    assert kind == "select"
    assert target is None
    assert ("RISK", "CUSTOMERS", "read") in refs
    assert ("RISK", "LOANS", "read") in refs
    assert ("DWH", "COLLATERALS", "read") in refs
    assert all(r[1] != "AKTIF" for r in refs)
    assert ("RISK", "CUSTOMERS", "CUST_ID", "RISK", "LOANS", "CUST_ID") in joins

    # CTAS test
    ctas = "CREATE TABLE a12345.tmp_pd AS SELECT t.id FROM risk.base_tbl t"
    kind2, target2, refs2, _ = kb.analyze(ctas)
    assert kind2 == "ctas"
    assert target2 == "A12345.TMP_PD"
    assert ("A12345", "TMP_PD", "write") in refs2
    assert ("RISK", "BASE_TBL", "read") in refs2

    # Fallback on non-standard / broken SQL syntax
    broken = "SELECT * FROM risk.tbl_a a, risk.tbl_b b WHERE a.id = b.id AND @@@BROKEN@@@"
    kind3, _, refs3, joins3 = kb.analyze(broken)
    assert kind3 == "select"
    assert ("RISK", "TBL_A", "read") in refs3
    assert ("RISK", "TBL_B", "read") in refs3
    assert ("RISK", "TBL_A", "ID", "RISK", "TBL_B", "ID") in joins3


def test_check_select_guards():
    assert core.check_select("SELECT 1 FROM DUAL;") == "SELECT 1 FROM DUAL"
    for bad in [
        "DELETE FROM risk.loans",
        "SELECT 1 FROM DUAL; DROP TABLE risk.loans",
        "CREATE TABLE x AS SELECT 1 FROM DUAL",
    ]:
        try:
            core.check_select(bad)
            assert False, f"Engellenmeliydi: {bad}"
        except ValueError:
            pass


def test_tablo_olustur_reddeder_baska_sema_gecersiz_ad_ve_yazma_sorgusu():
    class _Conn:
        username = "a12345"
    ctx = core.Ctx(_make_test_db(), _Conn())
    sel = "SELECT 1 FROM DUAL"
    prep, err = ctx.tablo_hazirla("HIST.YENI", sel)
    assert prep is None and "kendi şemasında" in err
    prep, err = ctx.tablo_hazirla("X; DROP TABLE Y", sel)
    assert prep is None and "Geçersiz tablo adı" in err
    prep, err = ctx.tablo_hazirla("YENI", "DELETE FROM HIST.CASH_LOANS")
    assert prep is None and err.startswith("ÇALIŞTIRILMADI")


def test_tablo_olustur_olcum_modunda_calismaz():
    sess, ctx = core.Session("x"), core.Ctx(_make_test_db(), None)
    calls = [{"id": "c1", "function": {"name": "tablo_olustur",
                                       "arguments": json.dumps({"tablo_adi": "T", "sql": "SELECT 1 FROM DUAL"})}}]
    assert core._process_calls(sess, ctx, calls, None, auto_approve=True) == "continue"
    assert sess.pending is None


# ------------------- Yanlış sayı üreten hatalar için regresyon testleri -------------------
class _Cur:
    def __init__(self, conn):
        self.conn, self.c, self.arraysize, self.prefetchrows = conn, conn.lite.cursor(), 0, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    description = property(lambda self: self.c.description)

    def execute(self, sql, params=None):
        self.conn.calisan.append(sql)
        if sql.startswith("EXPLAIN"):
            self.conn.agir = "BUYUK" in sql
        elif "plan_table" in sql:
            self.c.execute("SELECT ?, ?", (9e9, 9e9) if self.conn.agir else (1, 1))
        else:
            self.c.execute(sql, params or {})

    def fetchmany(self, n):
        return self.c.fetchmany(n)

    def fetchone(self):
        return self.c.fetchone()


class _FakeOracle:
    """SQLite üstünde küçük ambar: 10 kredi (bakiye 100), 5 müşteri, 10 kart, 2 şube."""
    username, call_timeout = "a12345", 0

    def __init__(self):
        self.calisan, self.agir = [], False
        self.lite = sqlite3.connect(":memory:", check_same_thread=False)
        self.lite.create_function("TO_CHAR", 1, lambda v: None if v is None else str(v))
        for sch in ("HIST", "EDW", "CARD", "LOOKUP"):
            self.lite.execute(f"ATTACH ':memory:' AS {sch}")
        self.lite.executescript("""CREATE TABLE HIST.LOANS(LOAN_ID, CUSTOMER_ID, GUARANTOR_ID, BRANCH_CD, BALANCE);
            CREATE TABLE EDW.CUSTOMER(CUSTOMER_ID, SEGMENT_CD); CREATE TABLE HIST.BUYUK(X);
            CREATE TABLE CARD.CARDS(CARD_NO, CUSTOMER_ID, BRANCH_CD, LIMIT_AMT);
            CREATE TABLE LOOKUP.LU_BRANCH(BRANCH_CD, BRANCH_NAME); INSERT INTO HIST.BUYUK VALUES(1);
            INSERT INTO LOOKUP.LU_BRANCH VALUES(0, 'A'), (1, 'B');""")
        self.lite.executemany("INSERT INTO HIST.LOANS VALUES(?,?,?,?,100)", [(i, i % 5, (i + 1) % 5, i % 2) for i in range(10)])
        self.lite.executemany("INSERT INTO EDW.CUSTOMER VALUES(?,?)", [(i, "KOBI" if i < 3 else "TICARI") for i in range(5)])
        self.lite.executemany("INSERT INTO CARD.CARDS VALUES(?,?,?,50)", [(i, i % 5, i % 2) for i in range(10)])

    def cursor(self):
        return _Cur(self)

    def rollback(self):
        pass


def _ambar():
    """Join'leri gerçek script'lerden çıkarılmış bilgi tabanı."""
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript(kb.SCHEMA_SQL)
    tablolar = {("HIST", "LOANS", 1_000_000): {"LOAN_ID": 1_000_000, "CUSTOMER_ID": 400_000, "GUARANTOR_ID": 90_000,
                                               "BRANCH_CD": 800, "BALANCE": None},
                ("EDW", "CUSTOMER", 500_000): {"CUSTOMER_ID": 500_000, "SEGMENT_CD": 5},
                ("CARD", "CARDS", 900_000): {"CARD_NO": 900_000, "CUSTOMER_ID": 450_000, "BRANCH_CD": 800, "LIMIT_AMT": 90},
                ("LOOKUP", "LU_BRANCH", 800): {"BRANCH_CD": 800, "BRANCH_NAME": 800}}
    for (o, t, n), cols in tablolar.items():
        db.execute("INSERT INTO objects(owner, name, type, num_rows, personal) VALUES(?,?,'TABLE',?,0)", (o, t, n))
        db.executemany("INSERT INTO columns(owner, table_name, column_id, column_name, data_type, num_distinct) "
                       "VALUES(?,?,?,?,'NUMBER',?)", [(o, t, i, c, d) for i, (c, d) in enumerate(cols.items())])
    scripts = ["SELECT 1 FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID",
               "SELECT 2 FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.GUARANTOR_ID",
               "SELECT 3 FROM CARD.CARDS k JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = k.CUSTOMER_ID"]
    for i in range(6):   # şube join'i en sık kullanılan
        scripts += [f"SELECT 1{i} FROM HIST.LOANS l JOIN LOOKUP.LU_BRANCH b ON b.BRANCH_CD = l.BRANCH_CD",
                    f"SELECT 2{i} FROM CARD.CARDS k JOIN LOOKUP.LU_BRANCH b ON b.BRANCH_CD = k.BRANCH_CD"]
    for i, s in enumerate(scripts):
        kb.add_snippets(db, [s], f"s{i}.sql", "file", "2026-01-01")
    kb.resolve_refs(db)
    core.init_db(db)
    return db


def _senaryo(monkeypatch, *cagrilar):
    it = iter(cagrilar)

    def chat(messages, tools=None, no_think=False):
        ad, args = next(it)
        return {"content": "", "_finish": "tool_calls",
                "tool_calls": [{"id": "c", "function": {"name": ad, "arguments": json.dumps(args)}}]}
    monkeypatch.setattr(core, "llm_chat", chat)
    monkeypatch.setattr(core, "log", lambda sess, ctx: None)


SISEN = ("SELECT b.BRANCH_NAME, SUM(l.BALANCE) T FROM HIST.LOANS l JOIN LOOKUP.LU_BRANCH b ON b.BRANCH_CD = l.BRANCH_CD "
         "JOIN CARD.CARDS k ON k.BRANCH_CD = b.BRANCH_CD GROUP BY b.BRANCH_NAME")


def test_split_alternatives_ortak_kosulu_korur():
    assert kb.split_alternatives([("ID", "ID"), ("DT", "DT")]) == [(("DT", "DT"), ("ID", "ID"))]
    assert sorted(kb.split_alternatives([("CUST", "ID"), ("GUAR", "ID"), ("DT", "DT")])) == [
        (("CUST", "ID"), ("DT", "DT")), (("DT", "DT"), ("GUAR", "ID"))]


def test_join_yolu_farkli_scriptlerin_kosullarini_birlestirmez():
    out = core.Ctx(_ambar()).join_yolu("HIST.LOANS", "EDW.CUSTOMER")
    assert "SEÇENEK 1: HIST.LOANS.CUSTOMER_ID = EDW.CUSTOMER.CUSTOMER_ID (" in out
    assert "SEÇENEK 2: HIST.LOANS.GUARANTOR_ID = EDW.CUSTOMER.CUSTOMER_ID (" in out
    assert "CUSTOMER_ID AND" not in out
    db = _ambar()                       # eski sürümle kurulmuş bilgi tabanı da çalışır
    db.execute("DROP TABLE join_variants")
    eski = core.Ctx(db).join_yolu("HIST.LOANS", "EDW.CUSTOMER")
    assert "SEÇENEK 2" in eski and "eski sürümle" in eski


def test_join_yolu_kod_tablosunu_kopru_yapmaz():
    db = _ambar()
    assert core.Ctx(db).join_yolu("HIST.LOANS", "CARD.CARDS").startswith("YOL: HIST.LOANS -> EDW.CUSTOMER -> CARD.CARDS")
    db.execute("DELETE FROM join_variants WHERE table1='CUSTOMER' OR table2='CUSTOMER'")
    out = core.Ctx(db).join_yolu("HIST.LOANS", "CARD.CARDS")
    assert "güvenilir join yolu yok" in out and "KULLANMA" in out


def test_sisen_toplam_yakalanir_dogru_toplam_uyarilmaz():
    ctx = core.Ctx(_ambar(), _FakeOracle())
    assert "TOPLAM ŞİŞMİŞ OLABİLİR" in ctx.sql_calistir(SISEN) and "5.0 kez" in ctx.runs[-1]["uyari"]
    assert "TOPLAM ŞİŞMİŞ OLABİLİR" in ctx.tekillik_kontrol(SISEN, ["BRANCH_NAME"])
    for dogru in [
        "SELECT b.BRANCH_NAME, SUM(l.BALANCE) T FROM HIST.LOANS l JOIN LOOKUP.LU_BRANCH b ON b.BRANCH_CD = l.BRANCH_CD GROUP BY b.BRANCH_NAME",
        "SELECT SUM(CASE WHEN c.SEGMENT_CD = 'KOBI' THEN 1 ELSE 0 END) N FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID",
        "WITH k AS (SELECT CUSTOMER_ID, SUM(BALANCE) B FROM HIST.LOANS GROUP BY CUSTOMER_ID), m AS (SELECT CUSTOMER_ID, "
        "SUM(LIMIT_AMT) L FROM CARD.CARDS GROUP BY CUSTOMER_ID) SELECT SUM(k.B) B, SUM(m.L) L FROM k JOIN m ON m.CUSTOMER_ID = k.CUSTOMER_ID",
    ]:
        out = ctx.sql_calistir(dogru)
        assert out.startswith("sorgu_no=") and ctx.runs[-1]["uyari"] == "", out


def test_agir_sorgu_kullanici_onayi_olmadan_calismaz(monkeypatch):
    q = "SELECT X FROM HIST.BUYUK"
    for cevap, calisti in (("Onaylandı, devam et.", True), ("tarih filtresi koy", False)):
        conn = _FakeOracle()
        sess, ctx = core.Session("x"), core.Ctx(_ambar(), conn)
        _senaryo(monkeypatch, ("sql_calistir", {"sql": q, "zorla": True}),
                 ("cevap_ver", {"cevap": "İşlem tamamlandı, sonuç 1.", "sorgu_no": 1 if calisti else 0}))
        assert core.run(sess, ctx) == "waiting" and sess.pending["kind"] == "agir_sorgu"
        assert q not in conn.calisan
        assert core.resume(sess, ctx, cevap) == "done"
        assert (q in conn.calisan) is calisti
    conn = _FakeOracle()                # ölçüm modunda onaylayacak kimse yok
    _senaryo(monkeypatch, ("sql_calistir", {"sql": q, "zorla": True}), ("cevap_ver", {"cevap": "Sorgu ağır, çalışmadı.", "sorgu_no": 0}))
    core.run(core.Session("x"), core.Ctx(_ambar(), conn), auto_approve=True)
    assert q not in conn.calisan


def test_cevap_calisan_sorguya_baglanir(monkeypatch):
    kobi = ("SELECT COUNT(*) N FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID "
            "WHERE c.SEGMENT_CD = 'KOBI'")
    sess, ctx = core.Session("x"), core.Ctx(_ambar(), _FakeOracle())
    _senaryo(monkeypatch, ("sql_calistir", {"sql": kobi}), ("sql_calistir", {"sql": "SELECT DISTINCT SEGMENT_CD FROM EDW.CUSTOMER"}),
             ("cevap_ver", {"cevap": "KOBİ segmentinde 7 kredi var.", "sql": "SELECT UYDURMA FROM HIST.LOANS"}),
             ("cevap_ver", {"cevap": "KOBİ segmentinde 7 kredi var.", "sorgu_no": 1}),
             ("cevap_ver", {"cevap": "KOBİ segmentinde 6 kredi var.", "sorgu_no": 1}))
    assert core.run(sess, ctx) == "done"
    assert sess.result["sql"] == kobi and sess.result["calisti"] and sess.result["uyari"] == ""
    assert ctx.last_df.iloc[0, 0] == 6 and ctx.last_sql == kobi and sess.n_red == 2
    # Model düzeltemezse cevap engellenmez, kullanıcı uyarılır
    sess, ctx = core.Session("x"), core.Ctx(_ambar(), _FakeOracle())
    _senaryo(monkeypatch, ("sql_calistir", {"sql": SISEN}), *[("cevap_ver", {"cevap": "A şubesinde 2500, B'de 2500.", "sorgu_no": 1})] * 3)
    assert core.run(sess, ctx) == "done" and "şişmiş" in sess.result["uyari"]


def test_number_missing_yuvarlama_ve_olcek():
    for metin, deger in (("6,2 milyar TL", 6213455123.0), ("1.234.568 TL", 1234567.89), ("oran %3,4", 0.0341), ("1.250 adet", 1250)):
        assert core.number_missing(metin, pd.DataFrame({"A": [deger]})) is None, metin
    assert core.number_missing("12 kredi var", pd.DataFrame({"A": [13]})) == 13


def test_olcum_karsilastirmasi():
    df = pd.DataFrame
    assert core.compare_results(df({"A": []}), df({"Z": []}))[:2] == ("İNCELE", None)
    assert core.compare_results(df({"A": []}), df({"A": [1]}))[0] == "YANLIŞ"
    assert core.compare_results(df({"A": [1234567.89]}), df({"A": [1234567.8900001]}))[0] == "DOĞRU"
    assert core.compare_results(df({"A": [1234567.89]}), df({"A": [1234567]}))[0] == "İNCELE"
    assert core.compare_results(df({"A": [6]}), df({"A": [7]}))[0] == "YANLIŞ"
    assert core.compare_results(df({"S": [1, 2], "H": [2, 1], "N": [5, 6]}), df({"N": [5, 6], "H": [2, 1], "S": [1, 2]}))[0] == "DOĞRU"


def test_check_select_plsql_fonksiyonunu_ve_gizlenmis_komutu_engeller():
    kotu = ("WITH FUNCTION f(p VARCHAR2 DEFAULT '--') RETURN NUMBER IS BEGIN EXECUTE IMMEDIATE 'DROP TABLE T'; "
            "RETURN 1; END; SELECT f FROM dual")
    try:
        core.check_select(kotu)
        assert False, "Engellenmeliydi"
    except ValueError:
        pass
    assert core.check_select("SELECT q'[a;b]' FROM T WHERE N = 'x--y; drop'")


def test_genis_tabloda_joinler_modele_ulasir():
    db = _ambar()
    db.executemany("INSERT INTO columns(owner, table_name, column_id, column_name, data_type, comments) VALUES('HIST','LOANS',?,?,'NUMBER',?)",
                   [(100 + i, f"RISK_PARAMETRE_KOLONU_{i}", "Kredi risk parametresi açıklaması " * 2) for i in range(150)])
    kart = core.short(core.Ctx(db).tablo_karti("HIST.LOANS"), core.TOOL_OUTPUT_CHARS)
    assert "CUSTOMER_ID = CUSTOMER_ID (1 dosya) YA DA GUARANTOR_ID = CUSTOMER_ID (1 dosya)" in kart


# ------------------- Script'lerden kaçırılan join'ler (kb_builder) -------------------
@pytest.fixture(params=["sqlglot", "regex"])
def cozumleyici(request, monkeypatch):
    """Aynı beklenti hem asıl çözümleyicide hem de sqlglot'un okuyamadığı sorgulardaki yedekte sağlanmalı."""
    if request.param == "regex":
        monkeypatch.setattr(kb, "_analyze_sqlglot", lambda sql: None)
    return request.param


def _joinler(sql):
    return kb.analyze(sql)[3]


KREDI_MUSTERI = ("EDW", "CUSTOMER", "CUSTOMER_ID", "HIST", "LOANS", "CUSTOMER_ID")
KART_SUBE = ("CARD", "CARDS", "BRANCH_CD", "LOOKUP", "LU_BRANCH", "BRANCH_CD")


def test_ayni_takma_ad_union_ve_cte_icinde_join_kaybettirmez(cozumleyici):
    a = "SELECT 1 FROM HIST.LOANS a JOIN EDW.CUSTOMER b ON a.CUSTOMER_ID = b.CUSTOMER_ID"
    b = "SELECT 2 FROM CARD.CARDS a JOIN LOOKUP.LU_BRANCH b ON a.BRANCH_CD = b.BRANCH_CD"
    for sql in (f"{a} UNION ALL {b}", f"WITH x AS ({a}), y AS ({b}) SELECT * FROM x a JOIN y b ON a.K = b.K",
                f"SELECT * FROM ({a}) t, ({b}) u", f"CREATE TABLE T1 AS {a} UNION {b}"):
        assert _joinler(sql) == {KREDI_MUSTERI, KART_SUBE}, sql


def test_ic_sorgu_dis_takma_adi_gorur_ama_golgelenen_ad_karismaz(cozumleyici):
    iliskili = "SELECT 1 FROM HIST.LOANS l WHERE EXISTS (SELECT 1 FROM EDW.CUSTOMER c WHERE c.CUSTOMER_ID = l.CUSTOMER_ID)"
    assert _joinler(iliskili) == {KREDI_MUSTERI}
    # İçteki l bir alt sorgu sonucu; dıştaki HIST.LOANS sanılmamalı
    golge = ("SELECT 1 FROM HIST.LOANS l WHERE EXISTS (SELECT 1 FROM (SELECT ID FROM CARD.CARDS) l "
             "JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.ID)")
    assert _joinler(golge) == set()


def test_join_using_kaydedilir(cozumleyici):
    assert _joinler("SELECT 1 FROM HIST.LOANS l JOIN EDW.CUSTOMER c USING (CUSTOMER_ID)") == {KREDI_MUSTERI}
    assert _joinler("SELECT 1 FROM A.T1 LEFT JOIN A.T2 USING (ID, DT)") == {
        ("A", "T1", "ID", "A", "T2", "ID"), ("A", "T1", "DT", "A", "T2", "DT")}
    assert _joinler("SELECT 1 FROM A.T1 JOIN A.T2 USING (ID) JOIN A.T3 USING (ID)") == {
        ("A", "T1", "ID", "A", "T2", "ID"), ("A", "T1", "ID", "A", "T3", "ID"), ("A", "T2", "ID", "A", "T3", "ID")}
    # Virgülle yazılan tablo USING'in tarafı değildir
    assert _joinler("SELECT 1 FROM A.T0, A.T1 JOIN A.T2 USING (ID)") == {("A", "T1", "ID", "A", "T2", "ID")}
    # Parantezli join'de T1, içteki X koşulunun tarafı değildir
    assert not any(j[1] == "T1" and "X" in j[2]
                   for j in _joinler("SELECT 1 FROM A.T1 JOIN (A.T2 JOIN A.T3 USING (X)) USING (Y)"))


def _join_kenarlari(db):
    return set(db.execute("SELECT table1, col1, table2, col2 FROM join_edges"))


def test_using_kolonunun_sahibi_katalogla_belirlenir(cozumleyici):
    db = _ambar()
    db.execute("DELETE FROM snippets")
    db.execute("DELETE FROM snippet_sources")
    # SEGMENT_CD LOANS'ta yok, CUSTOMER'da var
    db.execute("INSERT INTO objects(owner, name, type, personal) VALUES('LOOKUP','LU_SEGMENT','TABLE',0)")
    db.execute("INSERT INTO columns(owner, table_name, column_id, column_name) VALUES('LOOKUP','LU_SEGMENT',1,'SEGMENT_CD')")
    kb.add_snippets(db, ["SELECT 1 FROM HIST.LOANS JOIN EDW.CUSTOMER USING (CUSTOMER_ID) "
                         "JOIN LOOKUP.LU_SEGMENT USING (SEGMENT_CD)"], "u.sql", "file", "2026-01-01")
    kb.resolve_refs(db)
    assert _join_kenarlari(db) == {("CUSTOMER", "CUSTOMER_ID", "LOANS", "CUSTOMER_ID"),
                                   ("CUSTOMER", "SEGMENT_CD", "LU_SEGMENT", "SEGMENT_CD")}
    v = [x for x in kb.join_variants(db) if "HIST.LOANS" in (x["t1"], x["t2"])]
    assert [x["conds"] for x in v] == [[("CUSTOMER_ID", "CUSTOMER_ID")]]


def _python_scripti(db, kod, ad="p.py"):
    kb.add_snippets(db, kb.sql_from_python(kod), ad, "file", "2026-01-01")
    kb.resolve_refs(db)
    q = "SELECT st.owner, st.table_name FROM snippet_tables st JOIN snippet_sources ss USING(snippet_id) WHERE ss.source=?"
    return set(db.execute(q, (ad,)))


def test_fstring_semasi_tek_adaysa_tablo_ve_join_korunur(cozumleyici):
    db = _ambar()
    db.execute("DELETE FROM snippets")
    db.execute("DELETE FROM snippet_sources")
    kod = 'q = f"SELECT 1 FROM {sema}.LOANS l JOIN {sema}.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID WHERE l.X = {x}"'
    assert _python_scripti(db, kod) == {("HIST", "LOANS"), ("EDW", "CUSTOMER")}
    assert _join_kenarlari(db) == {("CUSTOMER", "CUSTOMER_ID", "LOANS", "CUSTOMER_ID")}


def test_fstring_tahmin_yurutmez(cozumleyici):
    db = _ambar()
    db.execute("INSERT INTO objects(owner, name, type, personal) VALUES('TEST','LOANS','TABLE',0)")
    # İki şemada da LOANS var: hangisi olduğu bilinemez (aynı dosyada HIST geçse bile)
    assert _python_scripti(db, 'q = f"SELECT 1 FROM {sema}.LOANS l, HIST.BILINEN b"\n') == set()
    # Şemanın yazılı kısmı aday elemeye yeter
    assert _python_scripti(db, 'q = f"SELECT 1 FROM HI{ek}.LOANS"', "p1.py") == {("HIST", "LOANS")}
    # Adın kendisi ya da başı değişken; eki değişken olan ad kısaltılıp başka tablo sanılmaz
    for i, ad in enumerate(("HIST.{t}", "HIST.{on}_LOANS", "EDW.CUSTOMER{ek}", "{t}")):
        assert _python_scripti(db, f'q = f"SELECT 1 FROM {ad} WHERE A = 1"', f"q{i}.py") == set(), ad
    assert _python_scripti(db, 'q = f"CREATE TABLE {hedef} AS SELECT 1 FROM EDW.CUSTOMER"', "w.py") == {("EDW", "CUSTOMER")}
    # Script'in kendi ara tablosu, başka şemadaki aynı adlı tabloya bağlanmaz
    kod = 'a = f"CREATE TABLE {s}.CARDS AS SELECT 1 FROM EDW.CUSTOMER"\nb = f"SELECT 1 FROM {s}.CARDS WHERE A = 1"'
    assert _python_scripti(db, kod, "t.py") == {("EDW", "CUSTOMER")}


def test_fstring_donemi_tablo_ailesine_baglanir(cozumleyici):
    db = _ambar()
    db.executemany("INSERT INTO objects(owner, name, type, personal) VALUES('HIST',?,'TABLE',0)",
                   [("ECL_202504",), ("ECL_202505",)])
    for i, ad in enumerate(("HIST.ECL_{donem}", "{sema}.ECL_{donem}", "HIST.ECL_{yil}{ay}", "HIST.ECL_2025{ay}", "ECL_{donem}")):
        kaynak = f"d{i}.py"
        assert _python_scripti(db, f'q = f"SELECT 1 FROM {ad} e WHERE A = 1"', kaynak) == set()  # dönem uydurulmaz
        assert db.execute("SELECT DISTINCT sf.owner, sf.family FROM snippet_families sf JOIN snippet_sources ss "
                          "USING(snippet_id) WHERE ss.source=?", (kaynak,)).fetchall() == [("HIST", "ECL_{DONEM}")], ad


def test_x_param_iceren_gercek_tablo_adi_bozulmaz(cozumleyici):
    db = _ambar()
    db.execute("INSERT INTO objects(owner, name, type, personal) VALUES('EDW','TAX_PARAM','TABLE',0)")
    assert _python_scripti(db, 'q = "SELECT 1 FROM EDW.TAX_PARAM WHERE A = 1"') == {("EDW", "TAX_PARAM")}


# ------------------- Kontrol edilemeyen toplam: cevap engellenmez, kullanıcı uyarılır, sayılır -------------------
TEK_TABLO = "SELECT SUM(BALANCE) T FROM HIST.LOANS"
JOIN_LISTE = "SELECT l.LOAN_ID, c.SEGMENT_CD FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID"
DOGRU_JOIN = "SELECT SUM(l.BALANCE) T FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID"


def _kontrol_dussun(monkeypatch):
    """Asıl sorgu çalışır, çoğalma kontrolü zaman aşımına uğrar."""
    asil = core.fetch_df

    def fetch(conn, sql, max_rows):
        if "COUNT(DISTINCT" in sql and "ROWID" in sql:
            raise RuntimeError("DPY-4024: call timeout")
        return asil(conn, sql, max_rows)
    monkeypatch.setattr(core, "fetch_df", fetch)


def _uzun_sursun(monkeypatch):
    """Her sorgu CHECK_MAX_SEC'ten uzun sürmüş görünür."""
    monkeypatch.setattr(core, "CHECK_MAX_SEC", -1)


def test_kontrol_edilemeyen_toplam_cevabi_engellemez_ama_uyarir(monkeypatch, tmp_path):
    for boz, neden in ((_kontrol_dussun, "call timeout"), (_uzun_sursun, "kontrol atlandı")):
        with monkeypatch.context() as m:
            boz(m)
            gercek_log = core.log
            _senaryo(m, ("sql_calistir", {"sql": DOGRU_JOIN}), ("cevap_ver", {"cevap": "Toplam bakiye 1000 TL.", "sorgu_no": 1}))
            m.setattr(core, "log", gercek_log)
            m.setattr(core, "LOG_PATH", str(tmp_path / "log.jsonl"))
            sess, ctx = core.Session("x"), core.Ctx(_ambar(), _FakeOracle())
            assert core.run(sess, ctx) == "done"
            assert sess.n_red == 0 and sess.result["cevap"] == "Toplam bakiye 1000 TL."
            assert "Toplam kontrol edilemedi" in sess.result["uyari"] and neden in sess.result["uyari"]
            kayit = json.loads((tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            assert [k["sorgu_no"] for k in kayit["kontrol_edilemedi"]] == [1]


def test_uzun_sorguda_yalnizca_joinli_toplam_uyarilir(monkeypatch):
    _uzun_sursun(monkeypatch)
    ctx = core.Ctx(_ambar(), _FakeOracle())
    for sql, beklenen in ((TEK_TABLO, False), (JOIN_LISTE, False), (DOGRU_JOIN, True),
                          ("SELECT COUNT(DISTINCT l.LOAN_ID) N FROM HIST.LOANS l JOIN EDW.CUSTOMER c ON c.CUSTOMER_ID = l.CUSTOMER_ID", False),
                          ("SELECT SUM(l.BALANCE) T FROM HIST.LOANS l, EDW.CUSTOMER c WHERE c.CUSTOMER_ID = l.CUSTOMER_ID", True)):
        assert ctx.sql_calistir(sql).startswith("ÇOĞALMA KONTROLÜ yapılmadı")
        assert bool(ctx.runs[-1]["kontrolsuz"]) is beklenen and ctx.runs[-1]["uyari"] == "", sql


def test_joinli_toplam_sqlglot_cozemezse_kelimelere_bakar(monkeypatch):
    def coz(*a):
        raise ValueError("çözülemedi")
    monkeypatch.setattr(core, "fanout_checks", coz)
    assert core.joinli_toplam(DOGRU_JOIN)
    assert core.joinli_toplam("SELECT SUM(l.B) FROM HIST.LOANS l, EDW.CUSTOMER c WHERE l.ID = c.ID")
    assert not core.joinli_toplam(TEK_TABLO) and not core.joinli_toplam(JOIN_LISTE)
    assert not core.joinli_toplam("SELECT SUM(BALANCE) FROM HIST.LOANS WHERE NOTLAR = 'join'")


def test_kontrol_sorgusu_yazilamayan_toplam_sessiz_gecmez():
    ctx = core.Ctx(_ambar(), _FakeOracle())
    ctx.sql_calistir("SELECT SUM(BALANCE) T FROM HIST.LOANS l JOIN (SELECT CUSTOMER_ID CID FROM EDW.CUSTOMER) ON CID = l.CUSTOMER_ID")
    assert "kontrol yazılamıyor" in ctx.runs[-1]["kontrolsuz"]


def test_bir_parca_kontrol_edilemese_de_bulunan_sisme_kaybolmaz(monkeypatch):
    ctx = core.Ctx(_ambar(), _FakeOracle())
    asil, sayac = ctx._kontrol_satiri, iter(range(9))

    def ikinci_duser(sql, kontrol):
        if next(sayac):
            raise RuntimeError("call timeout")
        return asil(sql, kontrol)
    monkeypatch.setattr(ctx, "_kontrol_satiri", ikinci_duser)
    ctx.sql_calistir(SISEN + " UNION ALL " + SISEN)
    assert next(sayac) == 2 and "şişmiş" in ctx.runs[-1]["uyari"] and ctx.runs[-1]["kontrolsuz"] == ""


def test_tekillik_kontrol_atlanan_kontrolu_tamamlar(monkeypatch):
    ctx = core.Ctx(_ambar(), _FakeOracle())
    with monkeypatch.context() as m:
        _uzun_sursun(m)
        ctx.sql_calistir(DOGRU_JOIN)
        ctx.sql_calistir(SISEN)
    assert all(r["kontrolsuz"] for r in ctx.runs)
    ctx.tekillik_kontrol(DOGRU_JOIN + ";", ["T"])
    ctx.tekillik_kontrol(SISEN, ["BRANCH_NAME"])
    assert not any(r["kontrolsuz"] for r in ctx.runs)
    assert ctx.runs[0]["uyari"] == "" and "şişmiş" in ctx.runs[1]["uyari"]


def test_olcum_kontrol_edilemeyenleri_sayar_ve_eski_tabloyu_tamamlar(monkeypatch):
    db = _ambar()
    db.execute(core.EVAL_SQL.replace(", kontrol_edilemedi INTEGER", ""))     # eski sürümle kurulmuş ölçüm tablosu
    db.execute("INSERT INTO eval_runs(run_id, sonuc) VALUES('20260101_000000', 'DOĞRU')")
    _kontrol_dussun(monkeypatch)
    _senaryo(monkeypatch, ("sql_calistir", {"sql": DOGRU_JOIN}), ("cevap_ver", {"cevap": "Toplam bakiye 1000 TL.", "sorgu_no": 1}))
    _, res = core.evaluate(db, _FakeOracle(), [("Toplam bakiye?", TEK_TABLO, "")])
    assert res.iloc[0]["sonuc"] == "DOĞRU" and res.iloc[0]["kontrol_edilemedi"] == 1
    gecmis = core.eval_history(db)
    assert len(gecmis) == 2 and gecmis.iloc[0]["kontrol_edilemedi"] == 1


def test_baslat_yalnizca_bu_bilgisayari_dinler(monkeypatch, tmp_path):
    import runpy
    import shutil
    import socket
    import subprocess
    import webbrowser
    shutil.copy(os.path.join(ROOT, "baslat.py"), tmp_path)       # .ajan_pid repoya yazılmasın
    komut, acilan, port = [], [], iter([1, 0])                   # önce kapalı, başlatınca açık

    class _Soket:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def settimeout(self, sn):
            pass

        def connect_ex(self, adres):
            return next(port)

    class _Surec:
        pid = 1

        def __init__(self, cmd, **k):
            komut.extend(cmd)
    monkeypatch.setattr(socket, "socket", _Soket)
    monkeypatch.setattr(subprocess, "Popen", _Surec)
    monkeypatch.setattr(webbrowser, "open", acilan.append)
    runpy.run_path(str(tmp_path / "baslat.py"))
    assert komut[komut.index("--server.address") + 1] == "127.0.0.1"
    assert acilan == ["http://127.0.0.1:8501"]
