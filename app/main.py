"""
Брошури - заявки от доставчици за рекламна брошура / компенсация.
Офисът качва бланката (или тя идва по имейл) -> Claude я разчита -> Мистрал добавя код,
рафтова цена и продажби -> Асен решава от телефона -> офисът сваля отговора и го праща.

Променливи: DATABASE_URL, ANTHROPIC_API_KEY, SECRET_KEY, USERS ("asen:1234:approver,ofis:5678:office"),
MSSQL_* / SOFIA_MSSQL_*, IMAP_HOST/USER/PASSWORD, TELEGRAM_TOKEN, TELEGRAM_CHAT_IDS, PUBLIC_URL.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from . import db, extras, kzp, mistral, parse, push

app = FastAPI(title="Брошури")
SECRET = os.getenv("SECRET_KEY", "dev-secret")
COOKIE = "br_session"
MAIL_EVERY = int(os.getenv("MAIL_EVERY_MIN", "5"))


# ---------- потребители ----------
def users() -> dict[str, dict]:
    out = {}
    for part in os.getenv("USERS", "admin:0000:admin").split(","):
        bits = [b.strip() for b in part.split(":")]
        if len(bits) >= 3 and bits[0]:
            out[bits[0].lower()] = {"pin": bits[1], "role": bits[2]}
    return out


def _sig(u: str) -> str:
    pin = users().get(u, {}).get("pin", "")
    return hmac.new(SECRET.encode(), f"{u}|{pin}".encode(), hashlib.sha256).hexdigest()[:40]


def me(request: Request) -> dict:
    c = request.cookies.get(COOKIE, "")
    u, _, s = c.partition(".")
    if u in users() and s and hmac.compare_digest(s, _sig(u)):
        return {"user": u, "role": users()[u]["role"]}
    raise HTTPException(401, "Влез отново.")


def approvers() -> list[str]:
    return [u for u, v in users().items() if v["role"] in ("approver", "admin")]


def office_users() -> list[str]:
    return [u for u, v in users().items() if v["role"] in ("office", "admin")]


def need(*roles):
    def dep(user: dict = Depends(me)):
        if user["role"] != "admin" and user["role"] not in roles:
            raise HTTPException(403, "Нямаш права за това.")
        return user
    return dep


class Login(BaseModel):
    user: str
    pin: str


@app.post("/api/login")
def login(p: Login):
    u = p.user.strip().lower()
    if u not in users() or not hmac.compare_digest(p.pin.strip(), users()[u]["pin"]):
        raise HTTPException(401, "Грешно име или ПИН.")
    r = JSONResponse({"user": u, "role": users()[u]["role"]})
    r.set_cookie(COOKIE, f"{u}.{_sig(u)}", max_age=60 * 60 * 24 * 90, httponly=True, samesite="lax",
                 secure=os.getenv("PUBLIC_URL", "").startswith("https"))
    return r


@app.post("/api/logout")
def logout():
    r = JSONResponse({"ok": True})
    r.delete_cookie(COOKIE)
    return r


@app.get("/api/me")
def whoami(user: dict = Depends(me)):
    return user


# ---------- приемане на бланка ----------
ITEM_COLS = ("name", "barcode", "saft", "base", "to_pct", "reg", "dto_pct", "promo", "comp")


def supkey(name: str | None) -> str:
    return " ".join((name or "").upper().replace("„", "").replace("“", "").replace('"', "").split())


def remember_reg(supplier: str | None, code: int | None, reg, source: str, user: str = "",
                 base=None, to_pct=None, form_id: int | None = None):
    """Запомня базовата цена, Т.О. и редовната доставна цена на доставчика за артикула -
    ползват се в следващата му брошура."""
    if not code or reg is None or not supkey(supplier):
        return
    db.q("""INSERT INTO supplier_prices (supplier, code, reg, base, to_pct, source, updated_by)
            VALUES (:s, :c, :r, :b, :t, :src, :u)
            ON CONFLICT (supplier, code) DO UPDATE SET reg=EXCLUDED.reg,
            base=COALESCE(EXCLUDED.base, supplier_prices.base), to_pct=COALESCE(EXCLUDED.to_pct, supplier_prices.to_pct),
            source=EXCLUDED.source, updated_by=EXCLUDED.updated_by, updated_at=now()""",
         s=supkey(supplier), c=int(code), r=reg, b=base, t=to_pct, src=source, u=user)
    db.q("""INSERT INTO price_history (supplier, code, reg, base, to_pct, form_id, source)
            VALUES (:s, :c, :r, :b, :t, :f, :src)""",
         s=supkey(supplier), c=int(code), r=reg, b=base, t=to_pct, f=form_id, src=source)


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def purchase_prices(codes: list[int]) -> dict[int, dict]:
    """Реални покупни цени от доставките в Мистрал: редовна (извън брошурите, последните 120 дни)
    и промо (в последната брошура). Промо цените важат от 7 дни преди до 7 дни след брошурата."""
    from datetime import date, timedelta as td
    from . import minmax
    try:
        dl = mistral.deliveries(codes, 150)
        win = minmax.promo_windows(codes, 200)
    except Exception as e:  # noqa: BLE001
        print("purchase_prices:", e, flush=True)
        return {}
    out = {}
    cut = date.today() - td(days=120)
    for code, rows in dl.items():
        ws = [(s - td(days=7), e + td(days=7), s, e) for s, e in win.get(code, [])]
        inside = lambda d: next((w for w in ws if w[0] <= d <= w[1]), None)  # noqa: E731
        regrows = sorted(((d, p) for d, p in rows if d >= cut and not inside(d)), reverse=True)
        reg = [p for d, p in regrows]
        o = {"reg": round(_median(reg), 4) if reg else None}
        if regrows:
            # сегашното ниво = последните 6 доставки; ако се различава от по-старите - цената е сменена
            now = _median([p for d, p in regrows[:6]])
            same = lambda p: abs(p / now - 1) <= 0.02  # noqa: E731
            start, run_old = None, 0
            for d, p in regrows:
                if same(p):
                    start, run_old = d, 0
                else:
                    run_old += 1
                    if run_old >= 5:
                        break
            old = [p for d, p in regrows if start and d < start and not same(p)]
            if old and len(old) >= 3:
                prev = _median(old)
                if abs(now / prev - 1) > 0.02:
                    o.update(reg=round(now, 4), prev=round(prev, 4), since=start)
        for w in ws:  # най-новата брошура, в която има доставки
            pr = [p for d, p in rows if w[0] <= d <= w[1]]
            if pr:
                o["promo"], o["period"] = round(_median(pr), 4), f"{w[2]:%d.%m}–{w[3]:%d.%m.%y}"
                break
        out[code] = o
    return out


def enrich_form(form_id: int) -> list[str]:
    items = db.rows("SELECT id, barcode, code FROM items WHERE form_id=:f ORDER BY pos", f=form_id)
    fm = db.one("SELECT supplier, source, region_varna, region_sofia FROM forms WHERE id=:id", id=form_id) or {}
    rv, rs = fm.get("region_varna"), fm.get("region_sofia")
    if rv is None and rs is None:
        rv = rs = True
    office, sup_key = fm.get("source") == "office", supkey(fm.get("supplier"))
    res, notes = mistral.enrich(items)
    from . import minmax
    mm, mm_notes = minmax.info([r["code"] for r in res if r.get("code")])
    notes += mm_notes
    buys = purchase_prices([r["code"] for r in res if r.get("code")])
    for r in res:
        b = buys.get(r.get("code") or -1, {})
        db.q("""UPDATE items SET buy_reg=:a, buy_promo=:b, buy_promo_period=:c, buy_prev=:p, buy_from=:s WHERE id=:id""",
             a=b.get("reg"), b=b.get("promo"), c=b.get("period"), p=b.get("prev"), s=b.get("since"), id=r["id"])
    for r in res:
        x = mm.get(r.get("code") or -1, {})
        if x.get("mm_sales30") is not None:
            r["sales30_varna"], r["sales30_sofia"] = x["mm_varna"], x["mm_sofia"]
        # продажбите, по които се смята „доплащаме“ - само за регионите в брошурата
        if r.get("sales30_varna") is not None or r.get("sales30_sofia") is not None:
            r["sales30"] = (r.get("sales30_varna") or 0) * bool(rv) + (r.get("sales30_sofia") or 0) * bool(rs)
        db.q("""UPDATE items SET margin30=:a, stock=:b, stores=:c, last_promo=:d, uplift=:e WHERE id=:id""",
             id=r["id"], a=x.get("margin30"), b=x.get("stock"), c=x.get("mm_stores"),
             d=x.get("last_promo"), e=x.get("uplift"))
        db.q("""UPDATE items SET barcode=COALESCE(barcode, :bc), vat=COALESCE(:vat, vat, 20),
                m_delivery=:md, m_delivery_date=:mdd WHERE id=:id""", id=r["id"], bc=r.get("barcode"),
             vat=r.get("vat"), md=r.get("last_delivery"), mdd=r.get("last_delivery_date"))
        # бланка от офиса без редовна цена: първо запомнената за този доставчик, после последната от Мистрал
        if office and r.get("code"):
            row = db.one("SELECT reg FROM items WHERE id=:id", id=r["id"])
            if row and row["reg"] is None:
                mem = db.one("SELECT reg, base, to_pct FROM supplier_prices WHERE supplier=:s AND code=:c",
                             s=sup_key, c=r["code"])
                if mem:
                    db.q("""UPDATE items SET reg=:v, base=COALESCE(base, :b), to_pct=COALESCE(to_pct, :t),
                            reg_src='запомнена' WHERE id=:id""", v=mem["reg"], b=mem["base"], t=mem["to_pct"], id=r["id"])
                elif r.get("avg_delivery") or r.get("last_delivery"):
                    db.q("UPDATE items SET reg=:v, reg_src='Мистрал (средна покупна)' WHERE id=:id",
                         v=r.get("avg_delivery") or r["last_delivery"], id=r["id"])
        db.q("""UPDATE items SET code=:code, m_name=COALESCE(:m_name, m_name), shelf=COALESCE(:shelf, shelf),
                avg_delivery=:avg_delivery, sales30=:sales30, sales30_varna=:sv, sales30_sofia=:ss,
                enriched_at=now() WHERE id=:id""",
             id=r["id"], code=r.get("code"), m_name=r.get("m_name"), shelf=r.get("shelf"),
             avg_delivery=r.get("avg_delivery"), sales30=r.get("sales30"),
             sv=r.get("sales30_varna"), ss=r.get("sales30_sofia"))
    return notes


def ingest(data: bytes, name: str, ctype: str, source: str = "upload", source_from: str | None = None,
           user: str = "") -> int:
    p = parse.parse(data, name, ctype)
    fid = db.one("""INSERT INTO forms (supplier, kind, brochure_no, promo_from, promo_to, price_from, price_to,
            deadline, region_varna, region_sofia, wanted_format, warnings, source, source_from,
            file_name, file_type, file_data, created_by)
        VALUES (:supplier, :kind, :brochure_no, :promo_from, :promo_to, :price_from, :price_to, :deadline,
            :region_varna, :region_sofia, :wanted_format, :warnings, :source, :source_from,
            :file_name, :file_type, :file_data, :created_by) RETURNING id""",
                 **{k: p[k] for k in ("supplier", "kind", "brochure_no", "promo_from", "promo_to", "price_from",
                                      "price_to", "deadline", "region_varna", "region_sofia", "wanted_format")},
                 warnings="\n".join(p["warnings"]), source=source, source_from=source_from,
                 file_name=name, file_type=ctype, file_data=data, created_by=user)["id"]
    for i, it in enumerate(p["items"], 1):
        db.q(f"""INSERT INTO items (form_id, pos, {', '.join(ITEM_COLS)})
                 VALUES (:f, :pos, {', '.join(':' + c for c in ITEM_COLS)})""", f=fid, pos=i, **it)
    notes = enrich_form(fid)
    db.q("UPDATE items SET reg_src='доставчик' WHERE form_id=:f AND reg IS NOT NULL", f=fid)
    for it in db.rows("SELECT code, reg, base, to_pct FROM items WHERE form_id=:f AND code IS NOT NULL AND reg IS NOT NULL",
                      f=fid):
        remember_reg(p["supplier"], it["code"], it["reg"], "бланка от доставчика", user, it["base"], it["to_pct"], fid)
    if notes:
        w = "\n".join(filter(None, ["\n".join(p["warnings"]), *notes]))
        db.q("UPDATE forms SET warnings=:w WHERE id=:id", w=w, id=fid)
    url = f"{extras.PUBLIC_URL}/#f{fid}" if extras.PUBLIC_URL else ""
    # Асен получава известие, когато офисът натисне „Изпрати на Асен“ (след проверка и поправки)
    return fid


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), user: dict = Depends(need("office"))):
    out, errs = [], []
    for f in files:
        data = await f.read()
        try:
            out.append(await run_in_threadpool(ingest, data, f.filename or "file", f.content_type or "",
                                               "upload", None, user["user"]))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{f.filename}: {e}")
    return {"ids": out, "errors": errs}


# ---------- нова брошура от офиса: доставчик -> артикули ----------
@app.get("/api/suppliers")
def suppliers(user: dict = Depends(need("office"))):
    from . import minmax
    return minmax.suppliers()


@app.get("/api/suppliers/articles")
def supplier_articles(name: str, user: dict = Depends(need("office"))):
    from . import minmax
    return minmax.articles(name)


@app.get("/api/articles/search")
async def article_search(q: str, supplier: str | None = None, user: dict = Depends(need("office"))):
    from . import minmax
    return await run_in_threadpool(minmax.search, q, supplier)


@app.get("/api/kzp")
def kzp_info(user: dict = Depends(me)):
    return kzp.meta() or {}


@app.post("/api/kzp/upload")
async def kzp_upload(file: UploadFile = File(...), user: dict = Depends(need("office"))):
    data = await file.read()
    try:
        n = await run_in_threadpool(kzp.load_xlsx, data, file.filename or "kzp.xlsx", user["user"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Файлът не става: {e}")
    return {"n": n}


@app.get("/api/kzp/report")
async def kzp_report(start: str | None = None, user: dict = Depends(me)):
    """Справка КЗП за брошура с начало `start`: кои артикули могат да влязат и кои не (активация 30/15 дни)."""
    from datetime import date as _date
    d0 = _date.fromisoformat(start) if start else _date.today()
    rows = db.rows("SELECT * FROM kzp ORDER BY grp, category, name")

    def run():
        from . import minmax
        acts = kzp.activations({r["code"]: (kzp.DAYS_SHORT if r["perishable"] else kzp.DAYS_LONG) for r in rows}, d0)
        mm, _ = minmax.info([r["code"] for r in rows])
        return acts, mm
    acts, mm = await run_in_threadpool(run)
    out = []
    for r in rows:
        a = acts.get(r["code"], [])
        x = mm.get(r["code"], {})
        out.append({**r, "days": kzp.DAYS_SHORT if r["perishable"] else kzp.DAYS_LONG,
                    "blocked": bool(a), "activations": [{**v, "start": v["start"].isoformat(), "end": v["end"].isoformat()} for v in a],
                    "free_from": (max(v["end"] for v in a) + timedelta(days=(kzp.DAYS_SHORT if r["perishable"]
                                                                               else kzp.DAYS_LONG) + 1)).isoformat() if a else None,
                    "sales30": x.get("mm_sales30"), "margin30": x.get("margin30"), "stock": x.get("stock")})
    return {"start": d0.isoformat(), "meta": kzp.meta(), "items": out}


@app.get("/api/kzp/codes")
def kzp_codes(user: dict = Depends(me)):
    return [r["code"] for r in db.rows("SELECT code FROM kzp")]


@app.get("/api/today")
def today_phrase():
    from zoneinfo import ZoneInfo
    d = datetime.now(ZoneInfo("Europe/Sofia")).date()
    try:
        from .phrases import today_phrase as tp
        return {"phrase": tp(d), "logo": os.getenv("LOGO_URL", "")}
    except Exception:  # noqa: BLE001
        return {"phrase": "Всяка цена в брошурата е обещание към квартала. Нека е честно и печелившо.",
                "logo": os.getenv("LOGO_URL", "")}


class NewForm(BaseModel):
    supplier: str
    codes: list[int]
    brochure_no: str | None = None
    promo_from: str | None = None
    promo_to: str | None = None
    price_from: str | None = None
    price_to: str | None = None
    region_varna: bool = True
    region_sofia: bool = True
    notify: bool = True   # само админ може да го спре (за тестове)


@app.post("/api/forms/new")
async def new_form(p: NewForm, user: dict = Depends(need("office"))):
    from . import minmax
    if not p.codes:
        raise HTTPException(400, "Избери поне един артикул.")
    names = minmax.names(p.codes)
    fid = db.one("""INSERT INTO forms (supplier, kind, brochure_no, promo_from, promo_to, price_from, price_to,
            region_varna, region_sofia, source, created_by)
        VALUES (:s, 'brochure', :b, :pf, :pt, :rf, :rt, :v, :so, 'office', :u) RETURNING id""",
                 s=p.supplier.strip(), b=p.brochure_no, pf=p.promo_from or None, pt=p.promo_to or None,
                 rf=p.price_from or None, rt=p.price_to or None, v=p.region_varna, so=p.region_sofia,
                 u=user["user"])["id"]
    for i, c in enumerate(p.codes, 1):
        db.q("INSERT INTO items (form_id, pos, name, code) VALUES (:f, :p, :n, :c)",
             f=fid, p=i, n=names.get(c, str(c)), c=c)
    notes = await run_in_threadpool(enrich_form, fid)
    if notes:
        db.q("UPDATE forms SET warnings=:w WHERE id=:id", w="\n".join(notes), id=fid)
    url = f"{extras.PUBLIC_URL}/#f{fid}" if extras.PUBLIC_URL else ""
    if p.notify or user["role"] != "admin":
        pass  # известието към Асен тръгва с бутона „Изпрати на Асен“
    return {"id": fid}


# ---------- четене ----------
def _num(v):
    return float(v) if v is not None else None


MIN_MARGIN = float(os.getenv("MIN_MARGIN", "20"))


def _item_calc(it: dict, kind: str) -> dict:
    reg, promo, comp = _num(it["reg"]), _num(it["promo"]), _num(it["comp"])
    cost = (reg - comp) if (kind == "comp" and reg is not None and comp is not None) else promo
    app_, shelf = _num(it["approved"]), _num(it["shelf"])
    sup_gives = comp if kind == "comp" else ((reg - promo) if reg is not None and promo is not None else None)
    if sup_gives is None and kind != "comp" and reg is not None:
        sup_gives = 0.0   # доставчикът още не е дал отстъпка - цялото намаление е наше
    it["cost"] = cost
    it["margin"] = round((app_ - cost) / cost * 100, 1) if app_ and cost else None   # надценка върху доставната
    # ако доставчикът още не е дал промо цена - маржът при сегашната редовна доставна (най-лошият случай)
    it["margin_at_reg"] = round((app_ - reg) / reg * 100, 1) if app_ and reg else None
    it["margin_best"] = it["margin"] if it["margin"] is not None else it["margin_at_reg"]
    it["reg_margin"] = round((shelf - reg) / reg * 100, 1) if shelf and reg else None
    it["off_pct"] = round((1 - app_ / shelf) * 100) if app_ and shelf else None
    it["funded"] = round((shelf - app_) - sup_gives, 4) if app_ and shelf and sup_gives is not None else None
    # каква промо доставна цена ни трябва, за да имаме MIN_MARGIN при тази рафтова цена
    it["need_delivery"] = round(app_ / (1 + MIN_MARGIN / 100), 4) if app_ else None
    it["need_dto"] = round((1 - it["need_delivery"] / reg) * 100, 1) if app_ and reg else None
    it["min_margin"] = MIN_MARGIN
    k = it.get("kzp")
    if k:
        # КЗП: маржът в промоцията не може да надминава регулярния марж
        it["kzp_max_price"] = (int(cost * (1 + it["reg_margin"] / 100) * 100 + 1e-6) / 100
                               if cost is not None and it["reg_margin"] is not None else None)
        it["kzp_ok_margin"] = (it["margin"] is None or it["reg_margin"] is None
                               or it["margin"] <= it["reg_margin"] + 0.05)
    it["checks"] = checks(it, kind)
    return it


def checks(it: dict, kind: str) -> list[str]:
    """Проверки за грешки на персонала - показват се в червено на реда."""
    out = []
    n = lambda k: float(it[k]) if it.get(k) is not None else None  # noqa: E731
    base, reg, promo, dto = n("base"), n("reg"), n("promo"), n("dto_pct")
    md, vat, app_, shelf, cost = n("m_delivery"), n("vat") or 20, n("approved"), n("shelf"), it.get("cost")
    k = it.get("kzp")
    if k:
        if k["activations"]:
            a = k["activations"][0]
            out.append(f"КЗП: артикулът е бил на активация {a['start'][8:10]}.{a['start'][5:7]}–{a['end'][8:10]}.{a['end'][5:7]}"
                       f"{(' (-' + format(a['discount'], '.0f') + '%)') if a.get('discount') else ''} в последните "
                       f"{k['days']} дни преди брошурата - НЕ може да влезе в брошурата.")
        if not it.get("kzp_ok_margin"):
            out.append(f"КЗП: надценката в промоцията {it['margin']:.1f}% е по-голяма от регулярната {it['reg_margin']:.1f}%. "
                       f"Промо цената трябва да е най-много {it['kzp_max_price']:.2f} €.")
    if base is not None and reg is not None and it.get("to_pct") is not None:
        calc = base * (1 - float(it["to_pct"]) / 100)
        if abs(calc - reg) > max(0.005, calc * 0.005):
            out.append(f"Редовната доставна {reg:.4f} не отговаря на базова − Т.О. = {calc:.4f}. Проверете бланката на доставчика.")
    pv = it.get("prev_reg")
    if pv and reg is not None and abs(reg - pv) / pv > 0.01:
        out.append(f"Редовната доставна {reg:.4f} е {'по-висока' if reg > pv else 'по-ниска'} с {abs(reg / pv - 1) * 100:.1f}% "
                   f"от предишната бланка на доставчика ({pv:.4f}, {it['prev_at'][8:10]}.{it['prev_at'][5:7]}).")
    if not it.get("code"):
        out.append("Няма наш код - артикулът не е намерен в Мистрал по баркода. "
                   "Потърси го по име в полето „Намери в Мистрал“ отдолу или напиши кода в „Наш код“.")
    avg = n("buy_reg") or n("avg_delivery") or md
    if reg and avg:
        net = avg / (1 + vat / 100)
        diff = (reg / avg - 1) * 100
        if abs(reg - net) / net < 0.06 and vat:
            out.append(f"Редовната цена {reg:.4f} изглежда БЕЗ ДДС (средна покупна без ДДС {net:.4f}). "
                       f"С ДДС {vat:.0f}% е {reg * (1 + vat / 100):.4f}.")
        bp = n("buy_prev")
        if bp and it.get("buy_reg") and abs(n("buy_reg") / bp - 1) > 0.02:
            ch = (n("buy_reg") / bp - 1) * 100
            fr = it.get("buy_from")
            fr = f"{fr:%d.%m}" if hasattr(fr, "strftime") else (str(fr)[8:10] + "." + str(fr)[5:7] if fr else "")
            out.append(f"{'ВДИГНАТА' if ch > 0 else 'НАМАЛЕНА'} ЦЕНА от {fr}: купувахме по {bp:.4f}, сега купуваме по "
                       f"{n('buy_reg'):.4f} ({ch:+.1f}%)."
                       + (" Бланката е с новата цена." if abs(diff) <= 1 else ""))
        if abs(reg - net) / net < 0.06 and vat:
            pass
        elif diff > 1:
            out.append(f"ВДИГНАТА ЦЕНА: в бланката редовната е {reg:.4f}, а "
                       f"{'редовно купуваме по' if it.get('buy_reg') else 'средната ни покупна цена в Мистрал е'} "
                       f"{avg:.4f} (+{diff:.1f}%). Доставчикът е вдигнал договорената цена - проверете.")
        elif diff < -10:
            out.append(f"Редовната цена {reg:.4f} е с {abs(diff):.0f}% под покупната ({avg:.4f}) - проверете дали е вярна.")
    if base is not None and reg is not None and base + 1e-6 < reg:
        out.append("Базовата цена е по-ниска от редовната доставна.")
    if kind != "comp" and promo is not None and reg is not None and promo > reg + 1e-6:
        out.append("Промо доставната цена е по-висока от редовната.")
    if dto is not None and dto > 40:
        out.append(f"Д.Т.О. {dto:.1f}% е необичайно голяма - проверете дали не е въведена цена вместо процент.")
    if n("to_pct") is not None and n("to_pct") > 40:
        out.append("Т.О. над 40% - проверете.")
    if app_ is not None and cost is not None and app_ <= cost:
        out.append("Промо цената на рафта е под доставната - губим от всяка бройка.")
    if app_ is not None and shelf is not None and app_ > shelf + 1e-6:
        out.append("Промо цената е по-висока от сегашната цена на рафта.")
    return out


SUMMARY = """SELECT f.id, f.supplier, f.kind, f.brochure_no, f.promo_from, f.promo_to, f.status, f.source,
    f.created_at, f.decided_by, f.decided_at, f.sent_at, f.ready_at, f.returned_at, f.urgent,
    CASE WHEN f.sent_at IS NOT NULL THEN 'sent'
         WHEN f.returned_at IS NOT NULL AND (f.ready_at IS NULL OR f.returned_at >= f.ready_at) THEN 'back'
         WHEN f.ready_at IS NOT NULL THEN 'asen' ELSE 'prep' END AS stage, f.warnings IS NOT NULL AND f.warnings <> '' AS has_warn,
    COUNT(i.id) AS n_items, COUNT(i.approved) AS n_approved
  FROM forms f LEFT JOIN items i ON i.form_id = f.id"""


@app.get("/api/forms")
def list_forms(user: dict = Depends(me)):
    return db.rows(SUMMARY + " GROUP BY f.id ORDER BY f.urgent DESC, (f.status='pending') DESC, f.created_at DESC LIMIT 300")


@app.get("/api/forms/{fid}")
def get_form(fid: int, user: dict = Depends(me)):
    f = db.one("SELECT * FROM forms WHERE id=:id", id=fid)
    if not f:
        raise HTTPException(404, "Няма такава бланка.")
    f.pop("file_data", None)
    items = db.rows("SELECT * FROM items WHERE form_id=:f ORDER BY pos", f=fid)
    codes = [it["code"] for it in items if it["code"]]
    prev = {}
    if codes:
        for r in db.rows("""SELECT DISTINCT ON (code) code, reg, base, to_pct, at, form_id FROM price_history
                            WHERE supplier=:s AND code = ANY(:c) AND COALESCE(form_id, -1) <> :f
                            ORDER BY code, at DESC""", s=supkey(f.get("supplier")), c=codes, f=fid):
            prev[r["code"]] = r
    for it in items:
        pr = prev.get(it["code"])
        it["prev_reg"] = float(pr["reg"]) if pr else None
        it["prev_at"] = pr["at"].date().isoformat() if pr else None
    kz = kzp.lookup([it["code"] for it in items])
    acts = {}
    if kz:
        from datetime import date as _date
        start = f.get("promo_from") or _date.today()
        try:
            acts = kzp.activations({c: (kzp.DAYS_SHORT if k["perishable"] else kzp.DAYS_LONG) for c, k in kz.items()}, start)
        except Exception as e:  # noqa: BLE001
            f["warnings"] = ((f.get("warnings") or "") + f"\nКЗП: не успях да проверя активациите ({e})").strip()
    for it in items:
        k = kz.get(it["code"])
        it["kzp"] = ({"category": k["category"], "perishable": k["perishable"],
                      "days": kzp.DAYS_SHORT if k["perishable"] else kzp.DAYS_LONG,
                      "activations": [{**a, "start": a["start"].isoformat(), "end": a["end"].isoformat()}
                                      for a in acts.get(it["code"], [])]} if k else None)
    f["items"] = [_item_calc(it, f["kind"]) for it in items]
    f["kzp_count"] = sum(1 for it in items if it["kzp"])
    return f


# ---------- решения ----------
class Decision(BaseModel):
    status: str | None = None
    fmt: str | None = None
    note: str | None = None
    supplier: str | None = None
    urgent: bool | None = None


@app.post("/api/forms/{fid}")
def update_form(fid: int, p: Decision, user: dict = Depends(me)):
    if p.status is not None:
        if user["role"] not in ("approver", "admin"):
            raise HTTPException(403, "Само Асен решава.")
        if p.status not in extras.ST:
            raise HTTPException(400, "Непознато решение.")
        db.q("UPDATE forms SET status=:s, decided_by=:u, decided_at=now() WHERE id=:id",
             s=p.status, u=user["user"], id=fid)
    if p.urgent is not None:
        db.q("UPDATE forms SET urgent=:v WHERE id=:id", v=p.urgent, id=fid)
    for k in ("fmt", "note", "supplier"):
        v = getattr(p, k)
        if v is not None:
            db.q(f"UPDATE forms SET {k}=:v WHERE id=:id", v=v.strip(), id=fid)
    return get_form(fid, user)


class ItemPatch(BaseModel):
    approved: float | None = None
    shelf: float | None = None
    code: int | None = None
    sales30: int | None = None
    item_note: str | None = None
    reg: float | None = None
    base: float | None = None
    to_pct: float | None = None
    dto_pct: float | None = None
    promo: float | None = None
    clear: list[str] = []      # изтрити полета на доставчика (празно поле)
    net: bool = False          # цените са въведени БЕЗ ДДС - системата добавя ДДС по ставката на артикула
    clear_approved: bool = False


def log_asen_edits(iid, before):
    """Запомня какво е сменил Асен в цените на доставчика: {поле: [старо, ново]} - пазим първоначалната стойност."""
    after = db.one("SELECT base, to_pct, reg, dto_pct, promo FROM items WHERE id=:id", id=iid)
    try:
        log = json.loads(before.get("asen_edits") or "{}")
    except Exception:
        log = {}
    for k in ("base", "to_pct", "reg", "dto_pct", "promo"):
        o = before.get(k); nw = after.get(k)
        o = float(o) if o is not None else None; nw = float(nw) if nw is not None else None
        if (o is None) != (nw is None) or (o is not None and abs(o - nw) > 1e-6):
            first = log[k][0] if k in log else o
            if (first is None and nw is None) or (first is not None and nw is not None and abs(first - nw) < 1e-6):
                log.pop(k, None)   # върнал е първоначалната стойност
            else:
                log[k] = [first, nw]
    db.q("UPDATE items SET asen_edits=:l WHERE id=:id", l=json.dumps(log) if log else None, id=iid)


@app.post("/api/items/{iid}")
def update_item(iid: int, p: ItemPatch, user: dict = Depends(me)):
    it = db.one("SELECT form_id FROM items WHERE id=:id", id=iid)
    if not it:
        raise HTTPException(404, "Няма такъв ред.")
    if (p.approved is not None or p.clear_approved) and user["role"] not in ("approver", "admin"):
        raise HTTPException(403, "Само Асен определя цената.")
    if p.clear_approved:
        db.q("UPDATE items SET approved=NULL WHERE id=:id", id=iid)
    for k in ("approved", "shelf", "code", "sales30", "item_note"):
        v = getattr(p, k)
        if v is not None:
            db.q(f"UPDATE items SET {k}=:v WHERE id=:id", v=(v.strip() or None) if k == "item_note" else v, id=iid)
    if p.item_note is not None:
        db.q("UPDATE items SET note_by=:u WHERE id=:id", u=user["user"], id=iid)
    # цени от доставчика, въведени от офиса: базова -> (Т.О.) -> редовна -> (Д.Т.О.) -> промо доставна
    prices = {k: getattr(p, k) for k in ("base", "to_pct", "reg", "dto_pct", "promo") if getattr(p, k) is not None}
    cl = [k for k in p.clear if k in ("base", "to_pct", "reg", "dto_pct", "promo")]
    is_asen = user["role"] == "approver"
    before = db.one("SELECT base, to_pct, reg, dto_pct, promo, asen_edits FROM items WHERE id=:id", id=iid) if is_asen else None
    if cl:
        if "dto_pct" in cl or "promo" in cl:
            cl = list(set(cl) | {"dto_pct", "promo"})
        db.q(f"UPDATE items SET {', '.join(k + '=NULL' for k in cl)} WHERE id=:id", id=iid)
    if prices and p.net:
        vat = float((db.one("SELECT vat FROM items WHERE id=:id", id=iid) or {}).get("vat") or 20)
        for k in ("base", "reg", "promo"):
            if k in prices:
                prices[k] = round(prices[k] * (1 + vat / 100), 4)
    if prices:
        cur = db.one("SELECT base, to_pct, reg, dto_pct, promo FROM items WHERE id=:id", id=iid)
        v = {k: (float(x) if x is not None else None) for k, x in cur.items()}
        v.update(prices)
        if ("base" in prices or "to_pct" in prices) and v["base"] is not None and "reg" not in prices:
            v["reg"] = round(v["base"] * (1 - (v["to_pct"] or 0) / 100), 4)
        if "promo" in prices and v["reg"]:
            v["dto_pct"] = round((1 - v["promo"] / v["reg"]) * 100, 2)
        elif v["dto_pct"] is not None and v["reg"] is not None:
            v["promo"] = round(v["reg"] * (1 - v["dto_pct"] / 100), 4)
        db.q("""UPDATE items SET base=:base, to_pct=:to_pct, reg=:reg, dto_pct=:dto_pct, promo=:promo,
                reg_src=:src, dto_src=CASE WHEN :dc THEN :src ELSE dto_src END WHERE id=:id""",
             id=iid, dc=("dto_pct" in prices or "promo" in prices), src="Асен" if is_asen else "офис", **v)
        row = db.one("""SELECT f.supplier, i.code FROM items i JOIN forms f ON f.id=i.form_id WHERE i.id=:id""", id=iid)
        remember_reg(row["supplier"], row["code"], v["reg"], "поправена", user["user"], v["base"], v["to_pct"], it["form_id"])
    if is_asen and (prices or cl):
        log_asen_edits(iid, before)
    if p.code is not None:
        enrich_form(it["form_id"])
        if not db.one("SELECT 1 AS x FROM items WHERE form_id=:f AND code IS NULL", f=it["form_id"]):
            w = db.one("SELECT warnings FROM forms WHERE id=:f", f=it["form_id"])["warnings"] or ""
            w = "\n".join(x for x in w.split("\n") if "без код" not in x and "Без пълен баркод" not in x)
            db.q("UPDATE forms SET warnings=:w WHERE id=:f", w=w, f=it["form_id"])
    return get_form(it["form_id"], user)


@app.post("/api/forms/{fid}/refresh")
async def refresh(fid: int, user: dict = Depends(me)):
    notes = await run_in_threadpool(enrich_form, fid)
    w = (db.one("SELECT warnings FROM forms WHERE id=:f", f=fid) or {}).get("warnings") or ""
    w = "\n".join(x for x in w.split("\n") if not x.startswith(("MinMaxAI:", "Мистрал ")))
    db.q("UPDATE forms SET warnings=:w WHERE id=:f", w="\n".join(filter(None, [w, *notes])), f=fid)
    f = get_form(fid, user)
    f["notes"] = notes
    return f


class AddItem(BaseModel):
    code: int
    copy_from: int | None = None   # ред, от който да се копират цените на доставчика


@app.post("/api/forms/{fid}/items")
async def add_item(fid: int, p: AddItem, user: dict = Depends(need("office"))):
    """Добавя артикул към бланката (напр. „Луканка и суджук“ на един ред в бланката на доставчика)."""
    from . import minmax
    if not db.one("SELECT id FROM forms WHERE id=:f", f=fid):
        raise HTTPException(404, "Няма такава бланка.")
    pos = (db.one("SELECT COALESCE(MAX(pos), 0) AS m FROM items WHERE form_id=:f", f=fid) or {}).get("m", 0) + 1
    src = db.one("SELECT * FROM items WHERE id=:i AND form_id=:f", i=p.copy_from, f=fid) if p.copy_from else None
    name = minmax.names([p.code]).get(p.code) or str(p.code)
    db.q("""INSERT INTO items (form_id, pos, name, code, saft, base, to_pct, reg, dto_pct, promo, comp, reg_src, item_note, note_by)
            VALUES (:f, :pos, :n, :c, :saft, :base, :to, :reg, :dto, :promo, :comp, :rs, :note, :u)""",
         f=fid, pos=pos, n=name, c=p.code, saft=src and src["saft"], base=src and src["base"], to=src and src["to_pct"],
         reg=src and src["reg"], dto=src and src["dto_pct"], promo=src and src["promo"], comp=src and src["comp"],
         rs=src and src["reg_src"], note=f"Добавен от офиса{' (цените като на ' + (src['name'] or '') + ')' if src else ''}",
         u=user["user"])
    await run_in_threadpool(enrich_form, fid)
    return get_form(fid, user)


@app.delete("/api/items/{iid}")
def delete_item(iid: int, user: dict = Depends(need("office"))):
    it = db.one("SELECT form_id FROM items WHERE id=:id", id=iid)
    if not it:
        raise HTTPException(404, "Няма такъв ред.")
    db.q("DELETE FROM items WHERE id=:id", id=iid)
    return get_form(it["form_id"], user)


@app.post("/api/forms/{fid}/ready")
def mark_ready(fid: int, user: dict = Depends(need("office"))):
    """Офисът е проверил бланката - отива при Асен (Telegram с линк)."""
    f = get_form(fid, user)
    db.q("UPDATE forms SET ready_at=now(), ready_by=:u WHERE id=:id", u=user["user"], id=fid)
    n_chk = sum(len(it["checks"]) for it in f["items"])
    kz = f.get("kzp_count") or 0
    url = f"{extras.PUBLIC_URL}/#f{fid}" if extras.PUBLIC_URL else ""
    push.send(approvers(), ("🔴 СПЕШНО · " if f.get("urgent") else "") + f"Брошура за цени: {f['supplier'] or 'доставчик'}",
              f"{len(f['items'])} арт." + (f", {kz} от КЗП" if kz else "") + (f", {n_chk} за проверка" if n_chk else "")
              + f" · подготви {user['user']}", f"/#f{fid}")
    return get_form(fid, user)


@app.post("/api/forms/{fid}/return")
def return_to_office(fid: int, user: dict = Depends(need("approver"))):
    """Асен натиска „Запис“: цените му са записани, празните Д.Т.О. се попълват автоматично
    (за 20% марж, при КЗП - не над регулярния марж) и бланката се връща при офиса за изпращане."""
    f = get_form(fid, user)
    if f["status"] in ("rejected", "counter") and not (f.get("note") or "").strip():
        what = "отказа" if f["status"] == "rejected" else "контраофертата"
        raise HTTPException(400, f"Напиши в бележката причината за {what} - Габи трябва да я каже на доставчика.")
    for it in f["items"]:
        if it.get("dto_pct") is not None or it.get("approved") is None or not it.get("reg") or f["kind"] == "comp":
            continue
        reg, app_ = float(it["reg"]), float(it["approved"])
        target = MIN_MARGIN
        if it.get("kzp") and it.get("reg_margin") is not None:
            target = min(target, float(it["reg_margin"]))
        need = app_ / (1 + target / 100)
        dto = max(0.0, round((1 - need / reg) * 100, 1))
        db.q("UPDATE items SET dto_pct=:d, promo=:p, dto_src='авто' WHERE id=:id",
             d=dto, p=round(reg * (1 - dto / 100), 4), id=it["id"])
    st = f["status"] if f["status"] != "pending" else "approved"
    push.send(office_users(), f"Асен върна: {f['supplier'] or 'бланка'}",
              f"{extras.ST.get(st, st)} · {sum(1 for x in f['items'] if x.get('approved') is not None)} цени - провери и прати на доставчика",
              f"/#f{fid}")
    db.q("""UPDATE forms SET status=:s, decided_by=COALESCE(decided_by, :u), decided_at=COALESCE(decided_at, now()),
            returned_at=now(), returned_by=:u WHERE id=:id""", s=st, u=user["user"], id=fid)
    return get_form(fid, user)


@app.post("/api/forms/{fid}/sent")
def mark_sent(fid: int, user: dict = Depends(need("office"))):
    db.q("UPDATE forms SET sent_at=now(), sent_by=:u WHERE id=:id", u=user["user"], id=fid)
    return get_form(fid, user)


@app.delete("/api/forms/{fid}")
def delete_form(fid: int, user: dict = Depends(need("office"))):
    db.q("DELETE FROM forms WHERE id=:id", id=fid)
    return {"ok": True}


# ---------- файлове ----------
def _fname(f: dict, suffix: str) -> str:
    base = "".join(ch for ch in (f.get("supplier") or "dostavchik") if ch.isalnum() or ch in " -_")[:40].strip()
    return f"{base} - {suffix}.xlsx"


def _dl(data: bytes, name: str, ctype: str) -> Response:
    from urllib.parse import quote
    return Response(data, media_type=ctype,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@app.get("/api/forms/{fid}/answer.xlsx")
def answer(fid: int, user: dict = Depends(me)):
    f = db.one("SELECT * FROM forms WHERE id=:id", id=fid)
    items = db.rows("SELECT * FROM items WHERE form_id=:f ORDER BY pos", f=fid)
    return _dl(extras.answer_xlsx(f, items), _fname(f, "отговор"), XLSX)


@app.get("/api/forms/{fid}/blank.xlsx")
def blank(fid: int, user: dict = Depends(me)):
    f = db.one("SELECT * FROM forms WHERE id=:id", id=fid)
    items = [_item_calc(it, f["kind"]) for it in db.rows("SELECT * FROM items WHERE form_id=:f ORDER BY pos", f=fid)]
    return _dl(extras.blank_xlsx(f, items), _fname(f, "бланка 6Б"), XLSX)


@app.get("/api/forms/{fid}/filled.xlsx")
def filled(fid: int, user: dict = Depends(me)):
    f = db.one("SELECT * FROM forms WHERE id=:id", id=fid)
    items = db.rows("SELECT * FROM items WHERE form_id=:f ORDER BY pos", f=fid)
    data = extras.fill_original(f, items)
    if not data:
        raise HTTPException(404, "Оригиналът не е Excel с колона „Одобрен“ - свали „Отговор“.")
    return _dl(data, _fname(f, "попълнена"), XLSX)


@app.get("/api/forms/{fid}/original")
def original(fid: int, user: dict = Depends(me)):
    f = db.one("SELECT file_name, file_type, file_data FROM forms WHERE id=:id", id=fid)
    if not f or not f["file_data"]:
        raise HTTPException(404, "Няма файл.")
    return _dl(bytes(f["file_data"]), f["file_name"] or "blanka", f["file_type"] or "application/octet-stream")


# ---------- система ----------
@app.get("/health")
def health():
    return {"ok": True, "mistral": mistral.regions(), "mail": bool(os.getenv("IMAP_HOST")),
            "ai": bool(os.getenv("ANTHROPIC_API_KEY"))}


@app.post("/api/admin/recalc-auto-dto")
def recalc_auto_dto(user: dict = Depends(need())):
    """Преизчислява автоматичните Д.Т.О. (неизпратени бланки) по формулата с надценка."""
    n = 0
    for f in db.rows("SELECT id FROM forms WHERE sent_at IS NULL AND kind <> 'comp'"):
        fm = get_form(f["id"], user)
        for it in fm["items"]:
            if it.get("dto_src") != "авто" or it.get("approved") is None or not it.get("reg"):
                continue
            reg, app_ = float(it["reg"]), float(it["approved"])
            target = MIN_MARGIN
            if it.get("kzp") and it.get("reg_margin") is not None:
                target = min(target, float(it["reg_margin"]))
            dto = max(0.0, round((1 - app_ / (1 + target / 100) / reg) * 100, 1))
            db.q("UPDATE items SET dto_pct=:d, promo=:p WHERE id=:id", d=dto, p=round(reg * (1 - dto / 100), 4), id=it["id"])
            n += 1
    return {"recalculated": n}


@app.get("/api/admin/probe")
async def probe(barcode: str, user: dict = Depends(need())):
    """Проверка на Мистрал по един баркод (само за админ)."""
    from . import minmax
    res, notes = await run_in_threadpool(mistral.enrich, [{"id": 0, "barcode": barcode, "code": None}])
    mm, n2 = await run_in_threadpool(minmax.info, [r["code"] for r in res if r.get("code")])
    return {"result": res, "minmax": mm, "notes": notes + n2}


@app.get("/api/admin/columns")
async def columns(table: str, code: int | None = None, user: dict = Depends(need())):
    """Колоните на таблица в Мистрал (+ един ред за артикул) - за проучване, само админ."""
    def run():
        with mistral.connect("varna") as conn:
            cur = conn.cursor()
            cols = mistral._cols(cur, table)
            row = None
            if code and "MATERIALCODE" in [c.upper() for c in cols]:
                cur.execute(f"SELECT TOP 1 * FROM [{table}] WITH (NOLOCK) WHERE MATERIALCODE = %s", (code,))
                row = {k: str(v) for k, v in (cur.fetchone() or {}).items()}
            return {"columns": cols, "row": row}
    return await run_in_threadpool(run)


@app.get("/api/admin/material")
async def adm_material(code: int, region: str = "varna", user: dict = Depends(need())):
    """Редовете на артикула в MATERIAL по обекти (средна/последна покупна) - за проверка, само админ."""
    def run():
        with mistral.connect(region) as conn:
            cur = conn.cursor()
            cur.execute("""SELECT m.LOCATIONID AS loc, m.STORAGEID AS st, m.QTY AS q, m.AVGDELIVERYPRICE AS ap,
                                  m.AVGDELIVERYPRICEWOTAX AS apn, m.LASTDELIVERYPRICE AS lp, m.LASTDELIVERYDATE AS ld, m.MATERIAL AS n
                           FROM MATERIAL m WITH (NOLOCK) WHERE m.MATERIALCODE = %s ORDER BY m.LASTDELIVERYDATE DESC""", (code,))
            return [{k: str(v) for k, v in r.items()} for r in cur.fetchall()]
    return await run_in_threadpool(run)


@app.get("/api/admin/deliveries")
async def adm_deliveries(code: int, days: int = 120, user: dict = Depends(need())):
    def run():
        with mistral.connect("varna") as conn:
            cur = conn.cursor()
            cur.execute("""SELECT TOP 60 LOCATIONID AS loc, OPERATIONDATE AS d, OPERATIONTYPE AS t, QTY AS q, PRICE AS p,
                                  LASTDELIVERYPRICE AS lp, AVGDELIVERYPRICE AS ap
                           FROM MATERIALQTYLOG WITH (NOLOCK)
                           WHERE MATERIALCODE = %s AND OPERATIONTYPE IN (2, 24) AND OPERATIONDATE >= DATEADD(day, -%s, GETDATE())
                           ORDER BY OPERATIONDATE DESC""", (code, days))
            return [{k: str(v) for k, v in r.items()} for r in cur.fetchall()]
    return await run_in_threadpool(run)


@app.post("/api/mail/check")
async def mail_now(user: dict = Depends(need("office"))):
    return {"new": await run_in_threadpool(extras.poll_mail, ingest)}


INDEX = Path(__file__).with_name("index.html")
LOGO = Path(__file__).with_name("static") / "logo.png"


STATIC = Path(__file__).with_name("static")


@app.get("/sw.js")
def sw():
    from fastapi.responses import FileResponse
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/icon-{n}.png")
def icon(n: int):
    from fastapi.responses import FileResponse
    if n not in (180, 192, 512):
        raise HTTPException(404)
    return FileResponse(STATIC / f"icon-{n}.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Брошури 300", "short_name": "Брошури", "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#2b2a28", "theme_color": "#2b2a28", "lang": "bg",
        "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]},
        media_type="application/manifest+json")


@app.get("/api/push/key")
def push_key():
    return {"key": push.PUB}


class PushSub(BaseModel):
    endpoint: str
    keys: dict


@app.post("/api/push/subscribe")
def push_subscribe(p: PushSub, user: dict = Depends(me)):
    push.subscribe(user["user"], {"endpoint": p.endpoint, "keys": p.keys})
    return {"ok": True}


@app.post("/api/push/test")
def push_test(user: dict = Depends(me)):
    n = push.send([user["user"]], "Брошури 300", "Известията работят ✓", "/")
    return {"sent": n}


@app.get("/logo.png")
def logo():
    from fastapi.responses import FileResponse
    return FileResponse(LOGO, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX.read_text(encoding="utf-8")


async def _mail_loop():
    while True:
        try:
            await run_in_threadpool(extras.poll_mail, ingest)
        except Exception as e:  # noqa: BLE001
            print("mail:", e, flush=True)
        await asyncio.sleep(MAIL_EVERY * 60)


@app.on_event("startup")
async def _start():
    db.init()
    kzp.init()
    push.init()
    db.q("""INSERT INTO price_history (supplier, code, reg, base, to_pct, source, at)
            SELECT supplier, code, reg, base, to_pct, source, updated_at FROM supplier_prices
            WHERE NOT EXISTS (SELECT 1 FROM price_history)""")
    if os.getenv("IMAP_HOST"):
        asyncio.create_task(_mail_loop())
