import csv, datetime as dt, hashlib, hmac, html, io, os, re, secrets, sqlite3, sys, time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from db_backend import PostgresConnection, postgres_schema

ROOT=Path(__file__).resolve().parent
DB=Path(os.getenv('CASHPOINT_DB', str(ROOT/'data'/'cashpoint.sqlite3')))
DATABASE_URL=os.getenv('CASHPOINT_DATABASE_URL','').strip()
# Never fall back to an ephemeral local database on Render.
if os.getenv('RENDER','').lower()=='true' and not DATABASE_URL:
    raise RuntimeError('CASHPOINT_DATABASE_URL must be configured on Render.')
SECURE=os.getenv('RENDER','').lower()=='true' or os.getenv('CASHPOINT_SECURE_COOKIE','0')=='1'
DEFAULT_WALLETS=('Bankily','Sedad','Masrivi','BIM','Click','Gaza pay')
app=FastAPI(title='CashPoint Manager',docs_url=None,redoc_url=None,openapi_url=None)
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')

SCHEMA="""
CREATE TABLE IF NOT EXISTS organizations(id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL, created TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','active','suspended')), subscription_until TEXT, suspension_reason TEXT NOT NULL DEFAULT '', tx_enabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS platform_admins(id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL, password TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS platform_sessions(token TEXT PRIMARY KEY, admin_id INTEGER NOT NULL REFERENCES platform_admins(id), csrf TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS subscription_history(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), admin_id INTEGER NOT NULL REFERENCES platform_admins(id), action TEXT NOT NULL CHECK(action IN ('activate','suspend')), old_status TEXT NOT NULL, old_until TEXT, new_until TEXT, amount INTEGER NOT NULL DEFAULT 0 CHECK(amount>=0), payment_reference TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL, created TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE);
CREATE INDEX IF NOT EXISTS subscription_org ON subscription_history(org_id,id);
CREATE TABLE IF NOT EXISTS points(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, kind TEXT NOT NULL DEFAULT 'point', UNIQUE(org_id,name), UNIQUE(org_id,id));
CREATE TABLE IF NOT EXISTS wallets(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, UNIQUE(org_id,name), UNIQUE(org_id,id));
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), username TEXT NOT NULL COLLATE NOCASE, name TEXT NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('owner','worker')), point_id INTEGER, active INTEGER NOT NULL DEFAULT 1, UNIQUE(org_id,username), UNIQUE(org_id,id), FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id), CHECK((role='owner' AND point_id IS NULL) OR (role='worker' AND point_id IS NOT NULL)));
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), csrf TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts(key TEXT PRIMARY KEY, count INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), point_id INTEGER NOT NULL, name TEXT NOT NULL, phone TEXT NOT NULL DEFAULT '', UNIQUE(org_id,point_id,name,phone), UNIQUE(org_id,point_id,id), FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id));
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES organizations(id), point_id INTEGER NOT NULL, wallet_id INTEGER, person_id INTEGER, user_id INTEGER NOT NULL, kind TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount>0), fee INTEGER NOT NULL DEFAULT 0 CHECK(fee>=0), cash INTEGER NOT NULL, float INTEGER NOT NULL, liability INTEGER NOT NULL, revenue INTEGER NOT NULL, reference TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, request_id TEXT NOT NULL, reversal_of INTEGER UNIQUE, UNIQUE(org_id,id), UNIQUE(org_id,request_id), FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id), FOREIGN KEY(org_id,wallet_id) REFERENCES wallets(org_id,id), FOREIGN KEY(org_id,point_id,person_id) REFERENCES people(org_id,point_id,id), FOREIGN KEY(org_id,user_id) REFERENCES users(org_id,id), FOREIGN KEY(org_id,reversal_of) REFERENCES ledger(org_id,id));
CREATE INDEX IF NOT EXISTS ledger_point ON ledger(org_id,point_id,created);
CREATE INDEX IF NOT EXISTS ledger_wallet ON ledger(org_id,point_id,wallet_id);
CREATE INDEX IF NOT EXISTS ledger_person ON ledger(org_id,person_id);
CREATE INDEX IF NOT EXISTS ledger_worker ON ledger(org_id,user_id,id);
CREATE TABLE IF NOT EXISTS daily_batches(id INTEGER PRIMARY KEY,org_id INTEGER NOT NULL REFERENCES organizations(id),point_id INTEGER NOT NULL,user_id INTEGER NOT NULL,day TEXT NOT NULL,created TEXT NOT NULL,request_id TEXT NOT NULL,UNIQUE(org_id,id),UNIQUE(org_id,request_id),FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id),FOREIGN KEY(org_id,user_id) REFERENCES users(org_id,id));
CREATE TABLE IF NOT EXISTS daily_batch_items(ledger_id INTEGER NOT NULL,org_id INTEGER NOT NULL,batch_id INTEGER NOT NULL,deposit_total INTEGER NOT NULL DEFAULT 0 CHECK(deposit_total>=0),withdrawal_total INTEGER NOT NULL DEFAULT 0 CHECK(withdrawal_total>=0),PRIMARY KEY(ledger_id),FOREIGN KEY(org_id,ledger_id) REFERENCES ledger(org_id,id),FOREIGN KEY(org_id,batch_id) REFERENCES daily_batches(org_id,id));
CREATE INDEX IF NOT EXISTS daily_batch_user ON daily_batches(org_id,user_id,day);
CREATE INDEX IF NOT EXISTS daily_batch_entries ON daily_batch_items(org_id,batch_id);
CREATE TABLE IF NOT EXISTS daily_sheets(id INTEGER PRIMARY KEY,org_id INTEGER NOT NULL REFERENCES organizations(id),point_id INTEGER NOT NULL,day TEXT NOT NULL,cash_open INTEGER CHECK(cash_open>=0),cash_close INTEGER CHECK(cash_close>=0),note TEXT NOT NULL DEFAULT '',created TEXT NOT NULL,updated TEXT NOT NULL,updated_by INTEGER NOT NULL,version INTEGER NOT NULL DEFAULT 1,request_id TEXT NOT NULL,UNIQUE(org_id,point_id,day),UNIQUE(org_id,id),FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id),FOREIGN KEY(org_id,updated_by) REFERENCES users(org_id,id));
CREATE TABLE IF NOT EXISTS daily_sheet_items(org_id INTEGER NOT NULL,sheet_id INTEGER NOT NULL,wallet_id INTEGER NOT NULL,opening INTEGER NOT NULL CHECK(opening>=0),closing INTEGER CHECK(closing>=0),profit INTEGER CHECK(profit>=0),PRIMARY KEY(sheet_id,wallet_id),FOREIGN KEY(org_id,sheet_id) REFERENCES daily_sheets(org_id,id),FOREIGN KEY(org_id,wallet_id) REFERENCES wallets(org_id,id));
CREATE TABLE IF NOT EXISTS daily_sheet_expenses(id INTEGER PRIMARY KEY,org_id INTEGER NOT NULL,sheet_id INTEGER NOT NULL,name TEXT NOT NULL,amount INTEGER NOT NULL CHECK(amount>0),FOREIGN KEY(org_id,sheet_id) REFERENCES daily_sheets(org_id,id));
CREATE INDEX IF NOT EXISTS daily_expense_sheet ON daily_sheet_expenses(org_id,sheet_id);
CREATE TABLE IF NOT EXISTS point_wallets(org_id INTEGER NOT NULL,point_id INTEGER NOT NULL,wallet_id INTEGER NOT NULL,PRIMARY KEY(point_id,wallet_id),FOREIGN KEY(org_id,point_id) REFERENCES points(org_id,id) ON DELETE CASCADE,FOREIGN KEY(org_id,wallet_id) REFERENCES wallets(org_id,id));
CREATE TABLE IF NOT EXISTS deposit_origins(ledger_id INTEGER PRIMARY KEY,org_id INTEGER NOT NULL,point_id INTEGER NOT NULL,moved TEXT NOT NULL,FOREIGN KEY(org_id,ledger_id) REFERENCES ledger(org_id,id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS deposit_origin_point ON deposit_origins(org_id,point_id);
"""

def connect():
    if DATABASE_URL: return PostgresConnection(DATABASE_URL)
    DB.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=20000')
    return c

def seed_default_wallets(c,org_id=None):
    # Add only missing wallet types, including for existing institutions.
    # Matching is case-insensitive; existing wallet IDs and balances are untouched.
    for name in DEFAULT_WALLETS:
        sql="""INSERT INTO wallets(org_id,name)
            SELECT o.id,? FROM organizations o
            WHERE NOT EXISTS (SELECT 1 FROM wallets w WHERE w.org_id=o.id AND LOWER(TRIM(w.name))=LOWER(?))"""
        args=(name,name)
        if org_id is not None: sql+=' AND o.id=?'; args+=(org_id,)
        c.execute(sql+' ON CONFLICT(org_id,name) DO NOTHING',args)

DEPOSIT_BOX='ودائع المؤسسة'
def deposit_box(c,org):
    """People's deposits belong to the institution. Their ledger rows sit in one
    reserved, never active points row, so no point's cash box contains them."""
    r=c.execute("SELECT id FROM points WHERE org_id=? AND kind='deposits'",(org,)).fetchone()
    if r: return r[0]
    name=DEPOSIT_BOX
    while c.execute('SELECT 1 FROM points WHERE org_id=? AND name=?',(org,name)).fetchone(): name+=' *'
    return c.execute("INSERT INTO points(org_id,name,active,kind) VALUES(?,?,0,'deposits') RETURNING id",(org,name)).fetchone()[0]

def move_deposits_to_institution(c):
    # Earlier releases kept deposits per point. Amounts, dates and receipt numbers
    # are unchanged; deposit_origins remembers the point each entry came from.
    # Accounts merge on name + phone; without a phone, equal names stay apart.
    stamp=now()
    for a in c.execute("SELECT a.*,p.name point FROM people a JOIN points p ON p.org_id=a.org_id AND p.id=a.point_id WHERE p.kind='point' ORDER BY a.id").fetchall():
        org=a['org_id']; box=deposit_box(c,org); name=a['name']
        if not a['phone'] and c.execute("SELECT 1 FROM people WHERE org_id=? AND point_id=? AND name=? AND phone=''",(org,box,name)).fetchone(): name+=' — '+a['point']
        person=person_id(c,org,box,name,a['phone'])
        c.execute('INSERT INTO deposit_origins(ledger_id,org_id,point_id,moved) SELECT id,org_id,point_id,? FROM ledger WHERE org_id=? AND person_id=?',(stamp,org,a['id']))
        c.execute('UPDATE ledger SET point_id=?,person_id=? WHERE org_id=? AND person_id=?',(box,person,org,a['id']))
        c.execute('DELETE FROM people WHERE id=?',(a['id'],))

def person_id(c,org,box,name,phone):
    c.execute('INSERT INTO people(org_id,point_id,name,phone) VALUES(?,?,?,?) ON CONFLICT(org_id,point_id,name,phone) DO NOTHING',(org,box,name,phone))
    return c.execute('SELECT id FROM people WHERE org_id=? AND point_id=? AND name=? AND phone=?',(org,box,name,phone)).fetchone()[0]

def initdb():
    if DATABASE_URL:
        with connect() as c:
            c.begin_write(); c.execute_schema(postgres_schema(SCHEMA))
            c.execute('ALTER TABLE organizations ADD COLUMN IF NOT EXISTS tx_enabled BIGINT NOT NULL DEFAULT 0')
            c.execute("ALTER TABLE points ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'point'")
            seed_default_wallets(c); move_deposits_to_institution(c)
        return
    with connect() as c:
        if c.execute("SELECT 1 FROM sqlite_master WHERE name='points'").fetchone() and 'org_id' not in [r['name'] for r in c.execute('PRAGMA table_info(points)')]:
            raise RuntimeError('Legacy database detected. Back up and use a new database path; automatic migration is not supported.')
        c.execute('PRAGMA journal_mode=WAL'); c.executescript(SCHEMA)
        columns={r['name'] for r in c.execute('PRAGMA table_info(organizations)')}
        if 'status' not in columns:
            c.execute("ALTER TABLE organizations ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('pending','active','suspended'))")
        if 'subscription_until' not in columns: c.execute('ALTER TABLE organizations ADD COLUMN subscription_until TEXT')
        if 'suspension_reason' not in columns: c.execute("ALTER TABLE organizations ADD COLUMN suspension_reason TEXT NOT NULL DEFAULT ''")
        if 'tx_enabled' not in columns: c.execute('ALTER TABLE organizations ADD COLUMN tx_enabled INTEGER NOT NULL DEFAULT 0')
        if 'kind' not in [r['name'] for r in c.execute('PRAGMA table_info(points)')]: c.execute("ALTER TABLE points ADD COLUMN kind TEXT NOT NULL DEFAULT 'point'")
        seed_default_wallets(c); move_deposits_to_institution(c)

@contextmanager
def transaction():
    c=connect()
    try:
        if DATABASE_URL: c.begin_write()
        else: c.execute('BEGIN IMMEDIATE')
        yield c; c.commit()
    except BaseException:
        c.rollback(); raise
    finally: c.close()

def enc(s): return html.escape(str(s if s is not None else ''),quote=True)
def money(v): return f'{Decimal(v or 0)/100:,.2f}'
def cents(v, allow_zero=False):
    try:
        d=Decimal(str(v).strip())
        if not d.is_finite() or d<0 or d>Decimal('100000000000') or d!=d.quantize(Decimal('.01')) or (d==0 and not allow_zero): raise ValueError
        return int(d*100)
    except (InvalidOperation,ValueError,TypeError): raise ValueError('أدخل مبلغاً صحيحاً لا يزيد على منزلتين عشريتين.')
def val(form,k,maxlen=160,required=True):
    x=str(form.get(k,'')).strip()
    if (required and not x) or len(x)>maxlen: raise ValueError('تحقق من البيانات المدخلة.')
    return x

def password_hash(p):
    salt=secrets.token_hex(16); digest=hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(salt),600000).hex()
    return salt+'$'+digest

def verify(p,stored):
    try:
        salt,digest=stored.split('$'); got=hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(salt),600000).hex()
        return hmac.compare_digest(got,digest)
    except (ValueError,TypeError): return False

def now(): return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
def today(): return dt.datetime.now(dt.timezone.utc).date().isoformat()

def effective_status(o):
    if o['status']=='active' and o['subscription_until'] and o['subscription_until']<today(): return 'expired'
    return o['status']

STATUS_LABELS={'pending':'في انتظار التفعيل','active':'نشطة','suspended':'موقوفة','expired':'منتهية الاشتراك'}

def tenant_authorized(c,u):
    # Checked inside the same write transaction as every protected mutation.
    row=c.execute('SELECT o.status,o.subscription_until FROM organizations o JOIN users u ON u.org_id=o.id JOIN sessions s ON s.user_id=u.id WHERE o.id=? AND u.id=? AND u.active=1 AND s.token=? AND s.expires>?',(u['org_id'],u['id'],u['token'],int(time.time()))).fetchone()
    if not row or effective_status(row)!='active': raise ValueError('الاشتراك غير نشط أو انتهت صلاحية الجلسة. تواصل مع مدير المنصة.')

def current(req):
    token=req.cookies.get('cp_session','')
    if not token: return None
    with connect() as c:
        return c.execute('SELECT u.*,o.name org_name,o.code org_code,o.subscription_until,o.tx_enabled,s.csrf,s.token FROM sessions s JOIN users u ON u.id=s.user_id JOIN organizations o ON o.id=u.org_id WHERE s.token=? AND s.expires>? AND u.active=1 AND o.status=\'active\' AND (o.subscription_until IS NULL OR o.subscription_until>=?)',(hashlib.sha256(token.encode()).hexdigest(),int(time.time()),today())).fetchone()

def csrf(u): return f'<input type="hidden" name="csrf" value="{enc(u["csrf"])}"><input type="hidden" name="request_id" value="{secrets.token_urlsafe(24)}">'
def checked(u,f):
    if not hmac.compare_digest(str(f.get('csrf','')),u['csrf']): raise ValueError('انتهت صلاحية النموذج. أعد تحميل الصفحة.')

def owner(u): return u and u['role']=='owner'
def redirect(path='/'): return RedirectResponse(path,status_code=303)
def select(name,items,placeholder=None):
    return f'<select name="{name}" required>'+ (f'<option value="">{enc(placeholder)}</option>' if placeholder else '')+''.join(f'<option value="{enc(i)}">{enc(n)}</option>' for i,n in items)+'</select>'
def field(label,content): return f'<label class="field"><span>{label}</span>{content}</label>'
def input_(name,placeholder='',type_='text',required=True):
    return f'<input name="{name}" type="{type_}" placeholder="{enc(placeholder)}"'+(' required' if required else '')+ (' min="0" step="0.01"' if type_=='number' else '')+'>'
def button(label): return f'<button class="primary" type="submit">{label}</button>'
def card(title,body,sub=''): return f'<section class="card"><header><h2>{title}</h2>{f"<p>{sub}</p>" if sub else ""}</header>{body}</section>'
def form(u,action,body,label): return f'<form method="post" action="{action}">{csrf(u)}<div class="form-grid">{body}</div><div class="submit">{button(label)}</div></form>'
def table(headers,rows):
    if not rows: return '<div class="empty">لا توجد بيانات مسجلة بعد.</div>'
    return '<div class="table-wrap"><table><thead><tr>'+''.join(f'<th>{x}</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td>{x}</td>' for x in r)+'</tr>' for r in rows)+'</tbody></table></div>'

def navigation(u):
    """Transaction recording is an option each institution turns on in management."""
    nav=[('/register','التسجيل اليومي','▦'),('/deposits','ودائع المؤسسة','▣')]
    if u['tx_enabled']: nav+=[('/entry','تسجيل معاملة','↔'),('/daily','الإدخال اليومي المجمع','▤')]
    if not owner(u): return nav+[('/my-work','عملياتي الخاصة','≡')]
    if u['tx_enabled']: nav.append(('/funding','تمويل الصناديق','＋'))
    return [('/','الرئيسية','◫'),nav[0],('/days','تفاصيل الأيام','◷')]+nav[1:]+[('/ledger','سجل العمليات','≡'),('/management','إدارة النقاط والعمال','⚙')]
TX_OFF='تسجيل المعاملات غير مفعّل. يمكن لمسؤول المؤسسة تفعيله من صفحة الإدارة.'
def tx_required(c,u):
    if not c.execute('SELECT tx_enabled FROM organizations WHERE id=?',(u['org_id'],)).fetchone()[0]: raise ValueError(TX_OFF)
def page(u,title,body,msg='',status=200):
    msg_html=f'<div class="notice">{enc(msg)}</div>' if msg else ''
    if u:
        platform=u['role']=='platform'
        nav=[('/platform','إدارة المؤسسات','◫'),('/platform/history','سجل الاشتراكات','≡'),('/platform/account','حسابي','◎')] if platform else navigation(u)+[('/account','حسابي','◎')]
        home_url='/platform' if platform else '/'; logout_url='/platform/logout' if platform else '/logout'
        role_label='مدير المنصة' if platform else ('مسؤول المؤسسة' if owner(u) else 'عامل')
        sidebar='<aside><a class="brand" href="'+home_url+'"><span class="logo">C</span><span>CashPoint<small>إدارة نقاط الخدمات المالية</small></span></a><nav>'+''.join(f'<a href="{p}"><span>{ico}</span>{n}</a>' for p,n,ico in nav)+'</nav><div class="profile"><div class="avatar">'+enc(u['name'][:1])+'</div><div><b>'+enc(u['name'])+'</b><small>'+role_label+'</small></div></div><form method="post" action="'+logout_url+'">'+csrf(u)+'<button class="logout">تسجيل الخروج</button></form></aside>'
        content=f'<div class="shell">{sidebar}<main><div class="top"><div><div class="eyebrow">{enc(u["org_name"])} · {enc(u["org_code"])}</div><h1>{title}</h1></div><span class="date">{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}</span></div>{msg_html}{body}</main></div>'
    else: content=f'<main class="login">{msg_html}{body}</main>'
    return HTMLResponse(f'<!doctype html><html dir="rtl" lang="ar"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} | CashPoint</title><link rel="stylesheet" href="/static/style.css"></head><body>{content}</body></html>',status_code=status,headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Referrer-Policy':'same-origin','Content-Security-Policy':"default-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})

def failure(u,msg): return page(u,'لم تكتمل العملية',f'<section class="card"><p>{enc(msg)}</p><a class="secondary" href="/">العودة للرئيسية</a></section>',status=400)
def forbidden(u): return page(u,'غير مصرح', '<section class="card">ليس لديك صلاحية لهذا الإجراء.</section>',status=403)

def active_points(c,u): return [(r['id'],r['name']) for r in c.execute('SELECT * FROM points WHERE org_id=? AND active=1 ORDER BY name',(u['org_id'],))]
def point_label(r): return r['name'] if r['active'] or r['kind']=='deposits' else r['name']+' (محذوفة)'
def all_points(c,u): return [(r['id'],point_label(r)) for r in c.execute('SELECT * FROM points WHERE org_id=? ORDER BY active DESC,name',(u['org_id'],))]
def wallet_order(r):
    name=r['name'].strip().lower()
    order={n.lower():i for i,n in enumerate(DEFAULT_WALLETS)}
    return (order.get(name,len(order)),name,r['id'])

def active_wallets(c,u):
    rows=c.execute('SELECT id,name FROM wallets WHERE org_id=? AND active=1',(u['org_id'],)).fetchall()
    return [(r['id'],r['name']) for r in sorted(rows,key=wallet_order)]
def point_wallets(c,u,p):
    """Active wallets this point works with; a point with no choice has them all."""
    chosen={r[0] for r in c.execute('SELECT wallet_id FROM point_wallets WHERE org_id=? AND point_id=?',(u['org_id'],p))}
    return [(i,n) for i,n in active_wallets(c,u) if not chosen or i in chosen]

def set_point_wallets(c,u,p,form):
    names=dict(active_wallets(c,u))
    try: chosen={int(x) for x in form.getlist('wallet')}
    except ValueError: raise ValueError('المحفظة غير صالحة.')
    if not chosen: raise ValueError('اختر محفظة واحدة على الأقل لهذه النقطة.')
    if not chosen<=set(names): raise ValueError('المحفظة غير صالحة.')
    # A wallet still holding money cannot leave the point: its balance would
    # silently disappear from the capital.
    held,_,_=carried_balances(c,u['org_id'],p,END_OF_TIME); recorded=wallet_state(c,u['org_id'],p)[0]
    for w,name in names.items():
        if w not in chosen and (held.get(w) or recorded.get(w)): raise ValueError(f'لا يمكن إزالة محفظة {name}: رصيدها في هذه النقطة ليس صفراً.')
    c.execute('DELETE FROM point_wallets WHERE org_id=? AND point_id=?',(u['org_id'],p))
    for w in sorted(chosen): c.execute('INSERT INTO point_wallets(org_id,point_id,wallet_id) VALUES(?,?,?)',(u['org_id'],p,w))

def wallet_checks(options,checked=()):
    return '<fieldset class="checks"><legend>محافظ النقطة</legend>'+''.join(f'<label><input type="checkbox" name="wallet" value="{i}"'+(' checked' if i in checked else '')+f'> {enc(n)}</label>' for i,n in options)+'</fieldset>'

def point_id(c,u,f):
    p=int(f.get('point_id',0)) if owner(u) else u['point_id']
    if not p or not c.execute('SELECT 1 FROM points WHERE id=? AND org_id=? AND active=1',(p,u['org_id'])).fetchone(): raise ValueError('اختر نقطة نشطة.')
    return p

def point_picker(c,u,path,value):
    """Choose the point first, so that the form below lists only its wallets."""
    points=active_points(c,u) if owner(u) else []
    if owner(u) and not points: raise ValueError('أضف نقطة خدمة من صفحة الإدارة أولاً.')
    try: p=point_id(c,u,{'point_id':value or (points[0][0] if points else '')})
    except TypeError: raise ValueError('اختر نقطة نشطة.')
    if owner(u):
        options=''.join(f'<option value="{i}"'+(' selected' if i==p else '')+f'>{enc(n)}</option>' for i,n in points)
        top=card('نقطة الخدمة',f'<form method="get" action="{path}" class="actions">'+field('اختر النقطة',f'<select name="point_id">{options}</select>')+button('عرض')+'</form>')
    else: top=''
    name=c.execute('SELECT name FROM points WHERE id=? AND org_id=?',(p,u['org_id'])).fetchone()[0]
    return p,top,f'<input type="hidden" name="point_id" value="{p}">'+field('نقطة الخدمة',f'<div class="fixed">{enc(name)}</div>')

KINDS={'cashin':'إيداع في محفظة','cashout':'سحب من محفظة','daily_total':'إجمالي معاملات يومية','deposit':'وديعة باسم شخص','refund':'رد وديعة','cash_add':'تمويل الصندوق','cash_remove':'سحب تمويل الصندوق','wallet_add':'تمويل المحفظة','wallet_remove':'سحب تمويل المحفظة','cash_to_wallet':'تمويل المحفظة من الصندوق','wallet_to_cash':'استرجاع المحفظة إلى الصندوق','reverse':'عكس عملية'}

def today_modes(c,org,user,p,day):
    """Unreversed customer transactions for this user's point and UTC day."""
    last=(dt.date.fromisoformat(day)+dt.timedelta(days=1)).isoformat()
    rows=c.execute("""SELECT DISTINCT l.wallet_id,l.kind FROM ledger l
        WHERE l.org_id=? AND l.user_id=? AND l.point_id=? AND l.created>=? AND l.created<?
        AND l.kind IN ('cashin','cashout','daily_total')
        AND NOT EXISTS (SELECT 1 FROM ledger rev WHERE rev.org_id=l.org_id AND rev.reversal_of=l.id)
    """,(org,user,p,day,last))
    modes={}
    for r in rows: modes.setdefault(r['wallet_id'],set()).add(r['kind'])
    return modes

def balances(c,org,p,w=None,person=None):
    cash=c.execute('SELECT COALESCE(SUM(cash),0) FROM ledger WHERE org_id=? AND point_id=?',(org,p)).fetchone()[0]
    fl=c.execute('SELECT COALESCE(SUM(float),0) FROM ledger WHERE org_id=? AND point_id=? AND wallet_id=?',(org,p,w)).fetchone()[0] if w else 0
    debt=c.execute('SELECT COALESCE(SUM(liability),0) FROM ledger WHERE org_id=? AND point_id=? AND person_id=?',(org,p,person)).fetchone()[0] if person else 0
    return cash,fl,debt

def post(c,u,p,kind,amount,fee=0,w=None,person=None,reference='',note='',request_id='',reversal=None):
    tenant_authorized(c,u)
    org=u['org_id']
    deposit=kind in ('deposit','refund') or bool(reversal and reversal['person_id'])
    if deposit: p=deposit_box(c,org)
    elif not c.execute('SELECT 1 FROM points WHERE id=? AND org_id=? AND active=1',(p,org)).fetchone(): raise ValueError('النقطة غير صالحة.')
    if not owner(u) and kind!='deposit' and (p!=u['point_id'] or kind not in ('cashin','cashout')): raise ValueError('العملية غير مصرح بها.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}',request_id): raise ValueError('معرف الطلب غير صالح.')
    old=c.execute('SELECT id,user_id FROM ledger WHERE org_id=? AND request_id=?',(org,request_id)).fetchone()
    if old:
        if old['user_id']!=u['id']: raise ValueError('طلب غير صالح.')
        return old['id']
    if kind in ('cashin','cashout','wallet_add','wallet_remove','cash_to_wallet','wallet_to_cash'):
        if not w or not c.execute('SELECT 1 FROM wallets WHERE id=? AND org_id=? AND active=1',(w,org)).fetchone(): raise ValueError('اختر محفظة نشطة.')
        if w not in dict(point_wallets(c,u,p)): raise ValueError('هذه المحفظة غير مضافة إلى النقطة. أضفها من صفحة الإدارة.')
    created=now()
    if kind in ('cashin','cashout') and 'daily_total' in today_modes(c,org,u['id'],p,created[:10]).get(w,set()):
        raise ValueError('سجلت إجمالي اليوم لهذه المحفظة بالفعل؛ اطلب من المسؤول تصحيحه قبل تسجيل معاملات فردية.')
    if kind in ('deposit','refund'):
        if not person or not c.execute('SELECT 1 FROM people WHERE id=? AND point_id=? AND org_id=?',(person,p,org)).fetchone(): raise ValueError('صاحب الوديعة غير صالح.')
    if kind=='cashin': delta=(amount+fee,-amount,0,fee)
    elif kind=='cashout':
        if fee>amount: raise ValueError('العمولة أكبر من مبلغ السحب.')
        delta=(-amount+fee,amount,0,fee)
    elif kind=='deposit': delta=(amount,0,amount,0)
    elif kind=='refund': delta=(-amount,0,-amount,0)
    elif kind=='cash_add': delta=(amount,0,0,0)
    elif kind=='cash_remove': delta=(-amount,0,0,0)
    elif kind=='wallet_add': delta=(0,amount,0,0)
    elif kind=='wallet_remove': delta=(0,-amount,0,0)
    elif kind=='cash_to_wallet': delta=(-amount,amount,0,0)
    elif kind=='wallet_to_cash': delta=(amount,-amount,0,0)
    elif kind=='reverse' and reversal:
        delta=tuple(-reversal[k] for k in ('cash','float','liability','revenue'))
    else: raise ValueError('نوع العملية غير صالح.')
    cash,fl,debt=balances(c,org,p,w,person)
    if cash+delta[0]<0 or fl+delta[1]<0 or debt+delta[2]<0: raise ValueError('الرصيد المتاح لا يكفي لإتمام العملية. راجع المالك.')
    # Deposited cash is earmarked: reserve total outstanding customer liabilities.
    owed=c.execute('SELECT COALESCE(SUM(liability),0) FROM ledger WHERE org_id=? AND point_id=?',(org,p)).fetchone()[0]
    if cash+delta[0] < owed+delta[2]: raise ValueError('لا يمكن استخدام الأموال المحجوزة لأصحاب الودائع في هذه العملية.')
    cur=c.execute('INSERT INTO ledger(org_id,point_id,wallet_id,person_id,user_id,kind,amount,fee,cash,float,liability,revenue,reference,note,created,request_id,reversal_of) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id',(org,p,w,person,u['id'],kind,amount,fee,*delta,reference,note,created,request_id,reversal['id'] if reversal else None))
    return cur.fetchone()[0]

@app.get('/healthz')
def healthz():
    # Render polls this endpoint. Do not wake the metered Neon database on each poll.
    # The database schema is checked during startup, and requests use the database normally.
    return {'status':'ok'}

@app.get('/login')
def login(req:Request):
    if current(req): return redirect()
    token=secrets.token_urlsafe(32)
    b='<section class="login-card"><div class="brand"><span class="logo">C</span><span>CashPoint Manager<small>إدارة نقاط الخدمات المالية</small></span></div><h1>تسجيل الدخول</h1><p>ادخل بحسابك المخصص للنظام.</p><form method="post" action="/login"><input type="hidden" name="login_csrf" value="'+token+'">'+field('رمز المؤسسة','<input name="org_code" autocomplete="organization" required>')+field('اسم المستخدم','<input name="username" autocomplete="username" required>')+field('كلمة المرور','<input name="password" type="password" autocomplete="current-password" required>')+button('دخول')+'</form><div class="signup-link">مؤسسة جديدة؟ <a href="/signup">إنشاء حساب مؤسسة</a></div></section>'
    r=page(None,'تسجيل الدخول',b); r.set_cookie('cp_login',token,httponly=True,secure=SECURE,samesite='strict',max_age=600); return r

@app.get('/signup')
def signup(req:Request):
    if current(req): return redirect()
    if os.getenv('CASHPOINT_ALLOW_SIGNUP','1')!='1': return page(None,'التسجيل مغلق','<section class="login-card">التسجيل مغلق مؤقتاً. <a href="/login">الدخول</a></section>',status=403)
    token=secrets.token_urlsafe(32)
    b='<section class="login-card"><div class="brand"><span class="logo">C</span><span>CashPoint Manager</span></div><h1>إنشاء حساب مؤسسة</h1><p>سجل مؤسستك ليكون لها نظام مستقل ونقاط وعمال خاصون بها.</p><form method="post" action="/signup"><input type="hidden" name="signup_csrf" value="'+token+'">'+field('اسم المؤسسة',input_('org_name','مثلاً: مؤسسة الأمانة'))+field('رمز المؤسسة (حروف لاتينية وأرقام)',input_('org_code','amana'))+field('اسم المالك',input_('name'))+field('اسم المستخدم',input_('username','admin'))+field('كلمة المرور (12 حرفاً على الأقل)',input_('password',type_='password'))+field('تأكيد كلمة المرور',input_('confirm',type_='password'))+button('إنشاء المؤسسة')+'</form><div class="signup-link"><a href="/login">لديك حساب؟ تسجيل الدخول</a></div></section>'
    r=page(None,'تسجيل مؤسسة',b); r.set_cookie('cp_signup',token,httponly=True,secure=SECURE,samesite='strict',max_age=600); return r

@app.post('/signup')
async def signup_post(req:Request):
    if current(req): return redirect()
    if os.getenv('CASHPOINT_ALLOW_SIGNUP','1')!='1': return forbidden(None)
    f=await req.form(); token=req.cookies.get('cp_signup','')
    if not token or not hmac.compare_digest(token,str(f.get('signup_csrf',''))): return redirect('/signup')
    try:
        name=val(f,'name',100); org_name=val(f,'org_name',100); code=val(f,'org_code',50).lower(); username=val(f,'username',60); pw=val(f,'password',256)
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{2,49}',code) or not re.fullmatch(r'[A-Za-z0-9_.-]{3,60}',username): raise ValueError('رمز المؤسسة واسم المستخدم من 3 أحرف لاتينية أو أرقام على الأقل.')
        if len(pw)<12 or pw!=str(f.get('confirm','')): raise ValueError('كلمتا المرور غير متطابقتين أو أقل من 12 حرفاً.')
        key='signup:'+(req.client.host if req.client else 'unknown'); t=int(time.time())
        with transaction() as c:
            a=c.execute('SELECT * FROM login_attempts WHERE key=?',(key,)).fetchone()
            if a and a['until']>t and a['count']>=5: return page(None,'التسجيل مؤجل','<section class="login-card">حاول مرة أخرى بعد ساعة.</section>',status=429)
            count=a['count']+1 if a and a['until']>t else 1; until=a['until'] if a and a['until']>t else t+3600
            c.execute('INSERT INTO login_attempts VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET count=excluded.count,until=excluded.until',(key,count,until))
            org=c.execute('INSERT INTO organizations(code,name,created,status) VALUES(?,?,?,?) RETURNING id',(code,org_name,now(),'pending')).fetchone()[0]
            c.execute("INSERT INTO users(org_id,username,name,password,role) VALUES(?,?,?,?,'owner')",(org,username,name,password_hash(pw)))
            seed_default_wallets(c,org)
            c.execute('INSERT INTO points(org_id,name) VALUES(?,?)',(org,'النقطة الرئيسية'))
        r=page(None,'تم إنشاء المؤسسة',f'<section class="login-card"><div class="ok">✓</div><h1>تم إنشاء مؤسستك</h1><p>رمز المؤسسة: <b>{enc(code)}</b></p><p>الحساب في انتظار تفعيل الاشتراك من مدير المنصة. تواصل معه بعد الدفع. بعد التفعيل يمكنك إنشاء حسابات عمالك.</p><a class="secondary" href="/login">تسجيل الدخول</a></section>'); r.delete_cookie('cp_signup'); return r
    except (ValueError,sqlite3.IntegrityError) as e:
        msg=str(e) if isinstance(e,ValueError) else 'رمز المؤسسة مستخدم. اختر رمزاً آخر.'
        return page(None,'تعذر التسجيل',f'<section class="login-card"><p>{enc(msg)}</p><a class="secondary" href="/signup">العودة للتسجيل</a></section>',status=400)

@app.post('/login')
async def login_post(req:Request):
    f=await req.form(); token=req.cookies.get('cp_login','')
    if not token or not hmac.compare_digest(token,str(f.get('login_csrf',''))): return redirect('/login')
    org_code=str(f.get('org_code',''))[:60].strip(); username=str(f.get('username',''))[:100].strip(); password=str(f.get('password',''))[:1024]
    key='ip:'+ (req.client.host if req.client else 'unknown'); t=int(time.time())
    with transaction() as c:
        a=c.execute('SELECT * FROM login_attempts WHERE key=?',(key,)).fetchone()
        if a and a['until']>t and a['count']>=10: return page(None,'الدخول محظور مؤقتاً','<section class="login-card">حاول بعد 15 دقيقة.</section>',status=429)
        u=c.execute('SELECT u.*,o.status,o.subscription_until FROM users u JOIN organizations o ON o.id=u.org_id WHERE LOWER(o.code)=LOWER(?) AND LOWER(u.username)=LOWER(?) AND u.active=1',(org_code,username)).fetchone()
        ok=verify(password,u['password'] if u else '0'*32+'$'+'0'*64)
        if not u or not ok:
            count=a['count']+1 if a and a['until']>t else 1; until=a['until'] if a and a['until']>t else t+900
            c.execute('INSERT INTO login_attempts VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET count=excluded.count,until=excluded.until',(key,count,until))
            return page(None,'تعذر الدخول','<section class="login-card"><h2>بيانات الدخول غير صحيحة</h2><a class="secondary" href="/login">حاول مجدداً</a></section>',status=401)
        c.execute('DELETE FROM login_attempts WHERE key=?',(key,))
        state=effective_status(u)
        if state!='active':
            return page(None,'الاشتراك غير نشط',f'<section class="login-card"><h2>{STATUS_LABELS[state]}</h2><p>حساب المؤسسة وجميع عمالها غير متاح حالياً. تواصل مع مدير المنصة لتفعيل الاشتراك. البيانات محفوظة.</p><a class="secondary" href="/login">العودة لتسجيل الدخول</a></section>',status=403)
        c.execute('DELETE FROM sessions WHERE expires<?',(t,))
        raw=secrets.token_urlsafe(32); c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(hashlib.sha256(raw.encode()).hexdigest(),u['id'],secrets.token_urlsafe(32),t+12*3600))
    r=redirect(); r.set_cookie('cp_session',raw,httponly=True,secure=SECURE,samesite='strict',max_age=12*3600); r.delete_cookie('cp_login'); return r

@app.post('/logout')
async def logout(req:Request):
    u=current(req)
    if u:
        try: checked(u,await req.form())
        except ValueError: return forbidden(u)
        with transaction() as c: c.execute('DELETE FROM sessions WHERE token=?',(u['token'],))
    r=redirect('/login'); r.delete_cookie('cp_session'); return r

REPORT_FIELDS=('cash','float','liability','revenue','day_count','day_in','day_out','day_rev','day_deposit','day_refund','deposited','refunded')

def financial_report(c,org,day):
    """Current balances and signed movements posted during a UTC day.

    Original transaction types classify reversals, whose deltas already have
    the opposite sign. Corrections apply on the day they are actually posted.
    All financial figures come from one aggregation of this tenant's ledger.
    """
    tomorrow=(dt.date.fromisoformat(day)+dt.timedelta(days=1)).isoformat()
    rows=c.execute("""
        WITH movements AS (
            SELECT l.*,COALESCE(original.kind,l.kind) AS operation_kind,
                   COALESCE(item.deposit_total,0) AS aggregate_in,COALESCE(item.withdrawal_total,0) AS aggregate_out,
                   CASE WHEN l.reversal_of IS NULL THEN 1 ELSE -1 END AS movement_sign,
                   CASE WHEN l.created>=? AND l.created<? THEN 1 ELSE 0 END AS in_day
            FROM ledger l
            LEFT JOIN ledger original ON original.org_id=l.org_id AND original.id=l.reversal_of
            LEFT JOIN daily_batch_items item ON item.org_id=l.org_id AND item.ledger_id=COALESCE(l.reversal_of,l.id)
            WHERE l.org_id=?
        )
        SELECT point_id,wallet_id,
            SUM(cash) cash,SUM(float) float,SUM(liability) liability,SUM(revenue) revenue,
            SUM(in_day) day_count,
            SUM(CASE WHEN in_day=1 AND operation_kind='cashin' THEN -float WHEN in_day=1 AND operation_kind='daily_total' THEN aggregate_in*movement_sign ELSE 0 END) day_in,
            SUM(CASE WHEN in_day=1 AND operation_kind='cashout' THEN float WHEN in_day=1 AND operation_kind='daily_total' THEN aggregate_out*movement_sign ELSE 0 END) day_out,
            SUM(CASE WHEN in_day=1 THEN revenue ELSE 0 END) day_rev,
            SUM(CASE WHEN in_day=1 AND operation_kind='deposit' THEN liability ELSE 0 END) day_deposit,
            SUM(CASE WHEN in_day=1 AND operation_kind='refund' THEN -liability ELSE 0 END) day_refund,
            SUM(CASE WHEN operation_kind='deposit' THEN liability ELSE 0 END) deposited,
            SUM(CASE WHEN operation_kind='refund' THEN -liability ELSE 0 END) refunded
        FROM movements GROUP BY point_id,wallet_id
    """,(day,tomorrow,org)).fetchall()
    def empty(): return dict.fromkeys(REPORT_FIELDS,0)
    def add(target,source):
        for k in REPORT_FIELDS: target[k]+=int(source[k] or 0)
    total=empty()
    point_rows=c.execute("SELECT id,name,active,kind FROM points WHERE org_id=? AND kind='point' ORDER BY active DESC,name",(org,)).fetchall()
    points={r['id']:{'name':point_label(r),**empty()} for r in point_rows}
    wallet_rows=c.execute('SELECT id,name FROM wallets WHERE org_id=? ORDER BY name',(org,)).fetchall()
    wallets={r['id']:{'name':r['name'],**empty()} for r in sorted(wallet_rows,key=wallet_order)}
    details={(p,w):empty() for p in points for w in wallets}
    for row in rows:
        p,w=row['point_id'],row['wallet_id']
        add(total,row)
        if p not in points: continue  # the institution's deposits
        add(points[p],row)
        if w is not None: add(wallets[w],row); add(details[p,w],row)
    # A deleted point disappears once it has no recorded figures; otherwise it is
    # kept, labelled, so that the rows always add up to the total.
    for r in point_rows:
        if not r['active'] and not any(points[r['id']][k] for k in REPORT_FIELDS):
            del points[r['id']]
            for w in wallets: del details[r['id'],w]
    return total,points,wallets,details

def wallet_report_row(label,r):
    return [label,money(r['float']),money(r['day_out']),money(r['day_in']),money(r['day_rev'])]

def deposit_account_card(total,day):
    rows=[[money(total[k]) for k in ('day_deposit','day_refund','deposited','refunded','liability')]]
    return card('حساب ودائع المؤسسة',table(['ترك اليوم','أخذ اليوم','مجموع ما ترك','مجموع ما أخذ','الباقي لأصحابها'],rows),'بالأوقية MRU · '+enc(day)+' · الودائع للمؤسسة كلها وليست ضمن صندوق أي نقطة.')

def metric_cards(cards):
    return '<div class="metrics">'+''.join(f'<div class="metric {cls}"><span>{label}</span><strong>{money(v)} <small>MRU</small></strong><p>{sub}</p></div>' for label,v,sub,cls in cards)+'</div>'

def transactions_overview(total,points,wallets,details,day,chosen):
    cards=[('رصيد المحافظ',total['float'],'جميع المحافظ الإلكترونية','wallet'),('الودائع المستحقة',total['liability'],'أموال محفوظة لأصحابها','deposit'),('الصناديق',total['cash']-total['liability'],'صناديق جميع النقاط، دون الودائع','cash'),('عمولات اليوم',total['day_rev'],'العمولات النقدية المسجلة','cash'),('إجمالي العمولات',total['revenue'],'منذ بدء التسجيل','wallet')]
    b='<h2 class="section-title">حسب المعاملات المسجلة</h2>'+metric_cards(cards)
    headers=['المحفظة','الرصيد الحالي','سحب الزبائن اليوم (+)','إيداع الزبائن اليوم (−)','عمولات اليوم']
    rows=[wallet_report_row(enc(w['name']),w) for w in wallets.values()]
    rows.append(wallet_report_row('<strong>الإجمالي</strong>',total))
    b+=card('الحركة اليومية للمحافظ',table(headers,rows),'بالأوقية MRU · '+enc(day)+' · السحب يزيد رصيد المحفظة، والإيداع ينقصه. الرصيد يشمل التمويل والحركات السابقة.')
    b+=card('حسابات نقاط الخدمة',table(['النقطة','الصندوق','المحافظ','رأس مال النقطة','العمولات'],[[enc(r['name']),money(r['cash']),money(r['float']),money(r['float']+r['cash']),money(r['revenue'])] for r in points.values()]))
    if len(points)>1:
        b+=card('تفاصيل المحافظ حسب نقطة الخدمة',table(['النقطة']+headers,[[enc(points[p]['name'])]+wallet_report_row(enc(wallets[w]['name']),r) for (p,w),r in details.items() if w in chosen.get(p,()) or any(r.values())]))
    b+=f'<div class="footnote">عمليات اليوم: {total["day_count"]} · توقيت موريتانيا (UTC). تُخصم القيود المعكوسة في يوم تسجيل التصحيح. الودائع التزامات والعمولات ليست صافي الربح.</div>'
    return b

@app.get('/')
def home(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    if not owner(u): return redirect('/register')
    with connect() as c:
        day=today()
        total,points,wallets,details=financial_report(c,u['org_id'],day)
        org=u['org_id']; latest=latest_sheets(c,org); month=day[:8]+'01'; begin='0000-01-01'
        point_rows=c.execute("SELECT id,name,active,kind FROM points WHERE org_id=? AND kind='point' ORDER BY active DESC,name",(org,)).fetchall()
        capital={r['id']:point_capital(c,org,r['id']) for r in point_rows if r['active']}
        points_capital=sum(w+box for w,box in capital.values()); deposits_held=total['liability']
        periods=[(label,sheet_profit(c,org,first,day),sheet_expenses(c,org,first,day)) for label,first in (('اليوم',day),('هذا الشهر',month),('منذ البداية',begin))]
        _,profit,spent=periods[-1]
        cards=[('رأس مال المؤسسة',points_capital+deposits_held,'رأس مال النقاط + الودائع','capital'),('مجموع الربح',profit,'منذ بداية التسجيل','available'),('مجموع التكاليف',spent,'للعرض فقط، لا تُخصم','deposit'),('مجموع الودائع',deposits_held,'الباقي لأصحابها في المؤسسة','deposit')]
        b=''.join('<div class="notice warn">'+transfer_notice(r['name'],x)+'</div>' for r in point_rows if r['active'] and (x:=deposits_left_in_box(c,org,r['id'])))+'<div class="four">'+metric_cards(cards)+'</div>'
        sums=point_sums(c,org)
        prow=[[enc(point_label(r))]+([money(v) for v in (*capital[r['id']],sum(capital[r['id']]))] if r['active'] else ['—']*3)+[money(v) for v in sums.get(r['id'],(0,0))] for r in point_rows if r['active'] or r['id'] in sums]
        b+=card('رأس مال كل نقطة',table(['النقطة','المحافظ','الصندوق','رأس مال النقطة','مجموع الربح','مجموع التكاليف'],prow),'رأس مال النقطة = أرصدة محافظها + صندوقها، حسب آخر رصيد مسجل. بالأوقية MRU')
        b+=card('حساب رأس مال المؤسسة',table(['البيان','MRU'],[['مجموع رأس مال النقاط',money(points_capital)],['زائد الودائع الموجودة عند المؤسسة',money(deposits_held)],['<strong>رأس مال المؤسسة</strong>','<strong>'+money(points_capital+deposits_held)+'</strong>']]))
        b+=card('الربح والتكاليف',table(['الفترة','الربح','التكاليف'],[[label,money(g),money(e)] for label,g,e in periods]),'بالأوقية MRU · جميع النقاط')
        b+=card('آخر تسجيل يومي لكل نقطة',table(['النقطة','اليوم']+SHEET_HEADERS,[[enc(r['point']),sheet_link(r)]+sheet_figures(r) for r in latest])+'<div class="actions"><a class="secondary" href="/register">فتح التسجيل اليومي</a></div>','بالأوقية MRU')
        b+=deposit_account_card(total,day)
        if u['tx_enabled']: b+=transactions_overview(total,points,wallets,details,day,{i:dict(point_wallets(c,u,i)) for i in points})
    expiry=u['subscription_until']
    if expiry: b='<div class="notice">الاشتراك نشط حتى '+enc(expiry)+' (شامل هذا اليوم).</div>'+b
    return page(u,'نظرة عامة',b)

@app.get('/entry')
def entry(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    if not u['tx_enabled']: return failure(u,TX_OFF)
    with connect() as c:
        try: p,top,fixed=point_picker(c,u,'/entry',req.query_params.get('point_id'))
        except ValueError as e: return failure(u,'اختر نقطة نشطة.' if 'invalid literal' in str(e) else str(e))
        b=fixed+field('نوع المحفظة',select('wallet_id',point_wallets(c,u,p),'اختر المحفظة'))+field('نوع العملية',select('kind',[('cashin','إيداع في محفظة العميل'),('cashout','سحب من محفظة العميل')]))+field('المبلغ MRU',input_('amount','0.00','number'))+field('العمولة النقدية MRU', '<input type="number" name="fee" value="0" min="0" step="0.01" required>')+field('مرجع العملية / رقم الهاتف',input_('reference','اختياري',required=False))+field('ملاحظة',input_('note','اختياري',required=False))
        b=top+card('معاملة محفظة إلكترونية',form(u,'/entry',b,'حفظ المعاملة')+'<div class="actions"><a class="secondary" href="/daily">إدخال إجمالي اليوم بدلاً من المعاملات الفردية</a></div>','الإيداع: يزيد الصندوق وينقص رصيد المحفظة. السحب: العكس. تسجل العمولة النقدية المقبوضة فقط.')
        if not owner(u):
            rows=c.execute('SELECT id,kind,amount,fee,created FROM ledger WHERE org_id=? AND user_id=? AND kind IN (\'cashin\',\'cashout\') ORDER BY id DESC LIMIT 5',(u['org_id'],u['id'])).fetchall()
            b+=card('آخر معاملاتك',table(['الرقم','النوع','المبلغ','العمولة','التاريخ UTC'],[[r['id'],KINDS[r['kind']],money(r['amount']),money(r['fee']),r['created']] for r in rows]))
    return page(u,'إدخال المعاملات',b,req.query_params.get('msg',''))

@app.post('/entry')
async def entry_post(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    f=await req.form()
    try:
        checked(u,f); kind=val(f,'kind');
        if kind not in ('cashin','cashout'): raise ValueError('العملية غير مصرح بها.')
        with transaction() as c:
            tx_required(c,u); p=point_id(c,u,f); n=post(c,u,p,kind,cents(f.get('amount')),cents(f.get('fee'),True),int(f.get('wallet_id',0)),reference=val(f,'reference',120,False),note=val(f,'note',250,False),request_id=val(f,'request_id'))
        return redirect('/receipt/'+str(n))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر تسجيل العملية.')

def wallet_state(c,org,p):
    """A single consistent balance read for the selected point."""
    rows=c.execute('SELECT wallet_id,COALESCE(SUM(float),0) float,COALESCE(SUM(cash),0) cash,COALESCE(SUM(liability),0) liability FROM ledger WHERE org_id=? AND point_id=? GROUP BY wallet_id',(org,p)).fetchall()
    return ({r['wallet_id']:int(r['float']) for r in rows if r['wallet_id'] is not None},sum(int(r['cash']) for r in rows),sum(int(r['liability']) for r in rows))

def amount_input(name):
    return f'<input type="number" name="{name}" min="0" step="0.01" max="100000000000" placeholder="0.00" aria-label="{name}">'

@app.get('/daily')
def daily(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    if not u['tx_enabled']: return failure(u,TX_OFF)
    with connect() as c:
        day=today()
        points=active_points(c,u) if owner(u) else []
        if owner(u) and not points: return page(u,'الإدخال اليومي المجمع',card('نقطة الخدمة','أضف نقطة خدمة من صفحة الإدارة أولاً.'))
        try:
            p=point_id(c,u,{'point_id':req.query_params.get('point_id') or (points[0][0] if points else '')})
        except (ValueError,TypeError): return failure(u,'اختر نقطة خدمة صالحة.')
        pn=c.execute('SELECT name FROM points WHERE org_id=? AND id=?',(u['org_id'],p)).fetchone()[0]
        opts=point_wallets(c,u,p)
        modes=today_modes(c,u['org_id'],u['id'],p,day)
        state,cash,owed=wallet_state(c,u['org_id'],p) if owner(u) else ({},0,0)
        b=''
        if owner(u):
            selector='<select name="point_id">'+''.join(f'<option value="{i}"'+(' selected' if i==p else '')+f'>{enc(n)}</option>' for i,n in points)+'</select>'
            b+=card('نقطة الخدمة','<form method="get" action="/daily" class="actions">'+field('اختر النقطة',selector)+button('عرض')+'</form><p class="muted">صندوق هذه النقطة: '+money(cash-owed)+' MRU · <a href="/funding">تمويل الصندوق والمحافظ</a></p>')
        headers=['المحفظة']
        if owner(u): headers+=['الرصيد الحالي','الرصيد الافتتاحي لأول مرة']
        headers+=['إجمالي السحب (+)','إجمالي الإيداع (−)','العمولات النقدية','حالة التسجيل']
        rows=[]
        for wid,name in opts:
            used=modes.get(wid,set())
            row=[enc(name)]
            if owner(u):
                row+=[money(state.get(wid,0)),amount_input('opening_'+str(wid)) if wid not in state else 'مسجل سابقاً']
            row+=([amount_input(prefix+'_'+str(wid)) for prefix in ('out','in','fee')]+['متاح'] if not used else ['—','—','—','<span class="muted">'+('إجمالي مسجل' if 'daily_total' in used else 'معاملات فردية مسجلة')+'</span>'])
            rows.append(row)
        content=f'<form method="post" action="/daily">{csrf(u)}<input type="hidden" name="point_id" value="{p}"><input type="hidden" name="day" value="{day}"><div class="daily-grid">'+table(headers,rows)+'</div>'+field('مرجع الدفعة / ملاحظة',input_('note','اختياري',required=False))+'<div class="submit">'+button('حفظ الدفعة اليومية')+'</div></form>'
        b+=card('إجمالي اليوم · '+enc(pn),content,'سجل مجموع عملياتك غير المسجلة فقط. لكل مستخدم ومحفظة ونقطة في اليوم الواحد: إما معاملات فردية أو إجمالي واحد. اترك غير المستخدمة فارغة. الأرصدة الافتتاحية للمحافظ الجديدة لمسؤول المؤسسة فقط.')
        # Each employee sees only their own batches; the owner can see all at the selected point.
        q='SELECT b.*,u.name worker FROM daily_batches b JOIN users u ON u.org_id=b.org_id AND u.id=b.user_id WHERE b.org_id=? AND b.point_id=?'
        args=[u['org_id'],p]
        if not owner(u): q+=' AND b.user_id=?'; args.append(u['id'])
        recent=c.execute(q+' ORDER BY b.id DESC LIMIT 15',args).fetchall()
        b+=card('الدفعات السابقة',table(['الرقم','اليوم','المستخدم','الإيصال'],[[r['id'],enc(r['day']),enc(r['worker']),f'<a href="/daily/receipt/{r["id"]}">عرض الدفعة</a>'] for r in recent]))
    return page(u,'الإدخال اليومي المجمع',b)

@app.post('/daily')
async def daily_post(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    f=await req.form()
    try:
        checked(u,f); request_id=val(f,'request_id',100)
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}',request_id): raise ValueError('معرف الطلب غير صالح.')
        with transaction() as c:
            tenant_authorized(c,u)
            tx_required(c,u); org=u['org_id']; p=point_id(c,u,f)
            if not owner(u) and str(f.get('point_id',''))!=str(p): raise ValueError('النقطة غير مصرح بها.')
            prior=c.execute('SELECT id,user_id,point_id FROM daily_batches WHERE org_id=? AND request_id=?',(org,request_id)).fetchone()
            if prior:
                if prior['user_id']!=u['id'] or prior['point_id']!=p: raise ValueError('طلب غير صالح.')
                return redirect('/daily/receipt/'+str(prior['id']))
            created=now(); day=created[:10]
            if val(f,'day',10)!=day: raise ValueError('انتهى يوم العمل. أعد فتح صفحة الإدخال لليوم الجديد.')
            note=val(f,'note',250,False)
            opts=dict(point_wallets(c,u,p))
            for key in f.keys():
                if key.startswith(('opening_','out_','in_','fee_')):
                    if not re.fullmatch(r'(opening|out|in|fee)_[0-9]+',key) or int(key.split('_')[1]) not in opts or len(f.getlist(key))!=1:
                        raise ValueError('المحفظة غير صالحة أو مكررة.')
            modes=today_modes(c,org,u['id'],p,day)
            state,cash,owed=wallet_state(c,org,p)
            entries=[]; cash_delta=0
            for wid in opts:
                opening,out,dep,fee=(cents(f.get(f'{prefix}_{wid}') or '0',True) for prefix in ('opening','out','in','fee'))
                if not any((opening,out,dep,fee)): continue
                if opening and (not owner(u) or wid in state): raise ValueError('لا يمكن تكرار الرصيد الافتتاحي أو تعديله من حساب العامل.')
                if (out or dep or fee) and wid in modes: raise ValueError('توجد معاملات فردية أو إجمالي مسجل اليوم لإحدى المحافظ. صحح القيد أولاً لتجنب التكرار.')
                if state.get(wid,0)+opening+out-dep<0: raise ValueError('الرصيد النهائي لإحدى المحافظ غير كافٍ. راجع المسؤول أو قم بالتمويل.')
                cash_delta+=dep-out+fee
                entries.append((wid,opening,out,dep,fee))
            if not entries: raise ValueError('أدخل مبلغاً واحداً على الأقل.')
            if cash+cash_delta<owed: raise ValueError('صندوق النقطة لا يكفي لهذه الدفعة. راجع التمويل.')
            batch=c.execute('INSERT INTO daily_batches(org_id,point_id,user_id,day,created,request_id) VALUES(?,?,?,?,?,?) RETURNING id',(org,p,u['id'],day,created,request_id)).fetchone()[0]
            # The full batch is validated and committed atomically. Daily totals
            # represent a net settlement, not the order of individual transfers.
            for wid,opening,out,dep,fee in entries:
                if opening:
                    req_hash=hashlib.sha256(f'daily:{request_id}:{wid}:opening'.encode()).hexdigest()
                    lid=c.execute("""INSERT INTO ledger(org_id,point_id,wallet_id,user_id,kind,amount,fee,cash,float,liability,revenue,note,created,request_id)
                         VALUES(?,?,?,?,'wallet_add',?,0,0,?,0,0,?,?,?) RETURNING id""",(org,p,wid,u['id'],opening,opening,'رصيد افتتاحي لأول مرة',created,req_hash)).fetchone()[0]
                    c.execute('INSERT INTO daily_batch_items(ledger_id,org_id,batch_id) VALUES(?,?,?)',(lid,org,batch))
                if out or dep or fee:
                    req_hash=hashlib.sha256(f'daily:{request_id}:{wid}:total'.encode()).hexdigest()
                    lid=c.execute("""INSERT INTO ledger(org_id,point_id,wallet_id,user_id,kind,amount,fee,cash,float,liability,revenue,note,created,request_id)
                         VALUES(?,?,?,?,'daily_total',?,?,?,?,0,?,?,?,?) RETURNING id""",(org,p,wid,u['id'],out+dep or fee,fee,dep-out+fee,out-dep,fee,note,created,req_hash)).fetchone()[0]
                    c.execute('INSERT INTO daily_batch_items(ledger_id,org_id,batch_id,deposit_total,withdrawal_total) VALUES(?,?,?,?,?)',(lid,org,batch,dep,out))
        return redirect('/daily/receipt/'+str(batch))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر حفظ الدفعة اليومية.')

@app.get('/daily/receipt/{bid}')
def daily_receipt(req:Request,bid:int):
    u=current(req)
    if not u: return redirect('/login')
    with connect() as c:
        b=c.execute('SELECT b.*,p.name point,u.name worker FROM daily_batches b JOIN points p ON p.org_id=b.org_id AND p.id=b.point_id JOIN users u ON u.org_id=b.org_id AND u.id=b.user_id WHERE b.id=? AND b.org_id=?',(bid,u['org_id'])).fetchone()
        if not b or (not owner(u) and b['user_id']!=u['id']): return forbidden(u)
        items=c.execute("""SELECT l.*,i.deposit_total,i.withdrawal_total,w.name wallet,rev.id reversed_by
            FROM daily_batch_items i JOIN ledger l ON l.org_id=i.org_id AND l.id=i.ledger_id
            JOIN wallets w ON w.org_id=l.org_id AND w.id=l.wallet_id
            LEFT JOIN ledger rev ON rev.org_id=l.org_id AND rev.reversal_of=l.id
            WHERE i.org_id=? AND i.batch_id=? ORDER BY l.id""",(u['org_id'],bid)).fetchall()
        rows=[[enc(r['wallet']),KINDS[r['kind']],money(r['amount']) if r['kind']=='wallet_add' else '—',money(r['withdrawal_total']),money(r['deposit_total']),money(r['fee']),f'<a href="/receipt/{r["id"]}">#{r["id"]}</a>','معكوس' if r['reversed_by'] else 'مسجل'] for r in items]
        body=card('دفعة #'+str(bid),table(['المحفظة','النوع','الافتتاحي','السحب','الإيداع','العمولة','القيد','الحالة'],rows),enc(b['point'])+' · '+enc(b['worker'])+' · '+enc(b['day']))+'<div class="actions"><a class="secondary" href="/daily?point_id='+str(b['point_id'])+'">عودة إلى الإدخال اليومي</a></div>'
    return page(u,'إيصال الدفعة اليومية',body)

# Daily register: one sheet per point and day. Wallet and cash figures are counted
# balances typed by the user (NULL = not entered yet), so a sheet can be opened in
# the morning and closed in the evening. They never touch the ledger. People's
# deposits are held by the institution and are not part of any sheet.
SHEET_SQL="""SELECT s.id,s.point_id,s.day,s.cash_open,s.cash_close,p.name point,
    COALESCE(SUM(i.opening),0) w_open,COALESCE(SUM(i.closing),0) w_close,COALESCE(SUM(i.profit),0) profit,
    COALESCE(SUM(COALESCE(i.closing,i.opening)),0) w_now,
    COALESCE(SUM(CASE WHEN i.opening IS NOT NULL AND i.closing IS NULL THEN 1 ELSE 0 END),0) pending,
    COALESCE((SELECT SUM(e.amount) FROM daily_sheet_expenses e WHERE e.org_id=s.org_id AND e.sheet_id=s.id),0) expenses
    FROM daily_sheets s JOIN points p ON p.org_id=s.org_id AND p.id=s.point_id
    LEFT JOIN daily_sheet_items i ON i.org_id=s.org_id AND i.sheet_id=s.id
    WHERE s.org_id=?"""

def sheet_closed(s): return s['cash_open'] is not None and s['cash_close'] is not None and not s['pending']
def optional_money(v): return '—' if v is None else money(v)
def sheet_status(s): return '<span class="status-badge active">مكتمل</span>' if sheet_closed(s) else '<span class="status-badge pending">في انتظار الإغلاق</span>'
def sheet_link(s): return f'<a href="/register?point_id={s["point_id"]}&amp;day={enc(s["day"])}">{enc(s["day"])}</a>'
def sheet_figures(s): return [money(s['w_close']) if not s['pending'] else '—',optional_money(s['cash_close']),money(s['profit']),money(s['expenses']),sheet_status(s)]
SHEET_HEADERS=['المحافظ عند الإغلاق','الصندوق عند الإغلاق','ربح اليوم','المصاريف','الحالة']

def latest_sheets(c,org):
    return c.execute(SHEET_SQL+' AND p.active=1 AND s.day=(SELECT MAX(x.day) FROM daily_sheets x WHERE x.org_id=s.org_id AND x.point_id=s.point_id) GROUP BY s.id,p.id ORDER BY p.name',(org,)).fetchall()

def sheet_profit(c,org,first,last):
    return int(c.execute('SELECT COALESCE(SUM(i.profit),0) FROM daily_sheets s JOIN daily_sheet_items i ON i.org_id=s.org_id AND i.sheet_id=s.id WHERE s.org_id=? AND s.day>=? AND s.day<=?',(org,first,last)).fetchone()[0])

def sheet_expenses(c,org,first,last):
    return int(c.execute('SELECT COALESCE(SUM(e.amount),0) FROM daily_sheets s JOIN daily_sheet_expenses e ON e.org_id=s.org_id AND e.sheet_id=s.id WHERE s.org_id=? AND s.day>=? AND s.day<=?',(org,first,last)).fetchone()[0])

def point_sums(c,org):
    """All-time (profit, expenses) by point, for points that have daily sheets."""
    return {r['point_id']:(int(r['profit']),int(r['expenses'])) for r in c.execute("""SELECT s.point_id,
        COALESCE(SUM((SELECT SUM(i.profit) FROM daily_sheet_items i WHERE i.org_id=s.org_id AND i.sheet_id=s.id)),0) profit,
        COALESCE(SUM((SELECT SUM(e.amount) FROM daily_sheet_expenses e WHERE e.org_id=s.org_id AND e.sheet_id=s.id)),0) expenses
        FROM daily_sheets s WHERE s.org_id=? GROUP BY s.point_id""",(org,))}

def carried_balances(c,org,p,day):
    """Opening balances are typed once; afterwards they are the previous closing.

    Returns ({wallet: amount}, cash or None, names of figures whose previous day
    has not been closed, for which the last known opening is carried instead).
    """
    rows=c.execute("""SELECT i.wallet_id,i.opening,i.closing FROM daily_sheet_items i
        JOIN daily_sheets s ON s.org_id=i.org_id AND s.id=i.sheet_id
        JOIN (SELECT x.wallet_id,MAX(y.day) last_day FROM daily_sheet_items x JOIN daily_sheets y ON y.org_id=x.org_id AND y.id=x.sheet_id
              WHERE y.org_id=? AND y.point_id=? AND y.day<? GROUP BY x.wallet_id) latest
          ON latest.wallet_id=i.wallet_id AND latest.last_day=s.day
        WHERE s.org_id=? AND s.point_id=?""",(org,p,day,org,p)).fetchall()
    wallets={r['wallet_id']:r['opening'] if r['closing'] is None else r['closing'] for r in rows}
    last=c.execute('SELECT cash_open,cash_close FROM daily_sheets WHERE org_id=? AND point_id=? AND day<? AND cash_open IS NOT NULL ORDER BY day DESC LIMIT 1',(org,p,day)).fetchone()
    cash=None if not last else last['cash_open'] if last['cash_close'] is None else last['cash_close']
    return wallets,cash,any(r['closing'] is None for r in rows) or bool(last and last['cash_close'] is None)

END_OF_TIME='9999-12-31'
def point_capital(c,org,p):
    """(wallets, cash box): the last recorded balance of each, never deposits."""
    wallets,box,_=carried_balances(c,org,p,END_OF_TIME)
    return sum(wallets.values()),box or 0

def deposits_left_in_box(c,org,p):
    """Deposits moved to the institution that this point's last closing may still
    include, because the cash box has not been counted again since the move."""
    r=c.execute('SELECT COALESCE(SUM(l.liability),0) amount,MAX(o.moved) moved FROM deposit_origins o JOIN ledger l ON l.org_id=o.org_id AND l.id=o.ledger_id WHERE o.org_id=? AND o.point_id=?',(org,p)).fetchone()
    if not r['moved'] or r['amount']<=0: return 0
    sheets=c.execute('SELECT day,cash_close,updated FROM daily_sheets WHERE org_id=? AND point_id=? ORDER BY day DESC LIMIT 1',(org,p)).fetchone()
    if not sheets or (sheets['cash_close'] is not None and sheets['day']>=r['moved'][:10] and sheets['updated']>r['moved']): return 0
    return int(r['amount'])

def transfer_notice(name,amount):
    return f'انتقلت ودائع بقيمة {money(amount)} MRU من نقطة «{enc(name)}» إلى المؤسسة. إذا كان الصندوق المسجل لهذه النقطة يشملها، فهي محسوبة مرتين في رأس مال المؤسسة إلى أن تسجل إغلاق الصندوق من جديد دون الودائع. قد يظهر هذا المبلغ مرة واحدة كفرق في «مراجعة اليوم».'

def old_deposits_net(c,org,p,sheet):
    """Net deposits that were part of the point's cash on a day before the move."""
    r=c.execute('SELECT COALESCE(SUM(l.liability),0) FROM deposit_origins o JOIN ledger l ON l.org_id=o.org_id AND l.id=o.ledger_id WHERE o.org_id=? AND o.point_id=? AND substr(l.created,1,10)=? AND o.moved>?',(org,p,sheet['day'],sheet['updated'])).fetchone()
    return int(r[0])

def carry_forward(c,org,p,day):
    # Correcting an earlier day must also correct the openings that follow it.
    for later in c.execute('SELECT id,day FROM daily_sheets WHERE org_id=? AND point_id=? AND day>? ORDER BY day',(org,p,day)).fetchall():
        wallets,cash,_=carried_balances(c,org,p,later['day']); changed=0
        for w,value in wallets.items():
            changed+=c.execute('UPDATE daily_sheet_items SET opening=? WHERE org_id=? AND sheet_id=? AND wallet_id=? AND opening<>?',(value,org,later['id'],w,value)).rowcount
        if cash is not None: changed+=c.execute('UPDATE daily_sheets SET cash_open=? WHERE org_id=? AND id=? AND (cash_open IS NULL OR cash_open<>?)',(cash,org,later['id'],cash)).rowcount
        if changed: c.execute('UPDATE daily_sheets SET version=version+1 WHERE org_id=? AND id=?',(org,later['id']))

def deposit_box_id(c,org):
    r=c.execute("SELECT id FROM points WHERE org_id=? AND kind='deposits'",(org,)).fetchone()
    return r[0] if r else 0

def people_day(c,org,p,day):
    """What each person left and took during a UTC day; corrections are signed."""
    tomorrow=(dt.date.fromisoformat(day)+dt.timedelta(days=1)).isoformat()
    sql="""SELECT a.id,a.name,a.phone,
        COALESCE(SUM(CASE WHEN l.created<? THEN l.liability ELSE 0 END),0) before_day,
        COALESCE(SUM(CASE WHEN l.created>=? AND COALESCE(o.kind,l.kind)='deposit' THEN l.liability ELSE 0 END),0) left_in,
        COALESCE(SUM(CASE WHEN l.created>=? AND COALESCE(o.kind,l.kind)='refund' THEN -l.liability ELSE 0 END),0) taken,
        COALESCE(SUM(CASE WHEN l.created>=? THEN 1 ELSE 0 END),0) moves
        FROM people a JOIN ledger l ON l.org_id=a.org_id AND l.person_id=a.id
        LEFT JOIN ledger o ON o.org_id=l.org_id AND o.id=l.reversal_of
        WHERE a.org_id=? AND a.point_id=? AND l.created<?"""
    args=[day,day,day,day,org,p,tomorrow]
    rows=c.execute(sql+' GROUP BY a.id ORDER BY a.name,a.phone',args).fetchall()
    return [r for r in rows if r['moves'] or r['before_day']]

def register_day(u,value):
    day=today()
    if not value: return day
    try: chosen=dt.date.fromisoformat(value).isoformat()
    except ValueError: raise ValueError('التاريخ غير صالح.')
    if chosen>day: raise ValueError('لا يمكن التسجيل ليوم قادم.')
    if chosen!=day and not owner(u): raise ValueError('يمكن للعامل تسجيل اليوم الحالي فقط. راجع المسؤول للأيام السابقة.')
    return chosen

def sheet_input(name,label,value=None):
    shown='' if value is None else f'{Decimal(int(value))/100:.2f}'.removesuffix('.00')
    return f'<input type="number" name="{name}" min="0" step="0.01" max="100000000000" placeholder="0.00" value="{shown}" aria-label="{enc(label)}">'

@app.get('/register')
def register(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    org=u['org_id']; q=req.query_params
    with connect() as c:
        points=active_points(c,u) if owner(u) else []
        if owner(u) and not points: return page(u,'التسجيل اليومي',card('نقطة الخدمة','<a class="secondary" href="/management">أضف نقطة خدمة أولاً</a>'))
        try:
            p=point_id(c,u,{'point_id':q.get('point_id') or (points[0][0] if points else '')}); day=register_day(u,q.get('day'))
        except (ValueError,TypeError) as e: return failure(u,str(e))
        pn=c.execute('SELECT name FROM points WHERE org_id=? AND id=?',(org,p)).fetchone()[0]
        opts=point_wallets(c,u,p); b=''
        if owner(u):
            selector='<select name="point_id">'+''.join(f'<option value="{i}"'+(' selected' if i==p else '')+f'>{enc(n)}</option>' for i,n in points)+'</select>'
            b+=card('النقطة واليوم','<form method="get" action="/register" class="actions">'+field('النقطة',selector)+field('اليوم',f'<input type="date" name="day" value="{day}" max="{today()}">')+button('عرض')+'</form>')
        sheet=c.execute('SELECT s.*,w.name editor FROM daily_sheets s JOIN users w ON w.org_id=s.org_id AND w.id=s.updated_by WHERE s.org_id=? AND s.point_id=? AND s.day=?',(org,p,day)).fetchone()
        saved={}; opening={}; cash_open=cash_close=None
        if sheet:
            saved={r['wallet_id']:r for r in c.execute('SELECT * FROM daily_sheet_items WHERE org_id=? AND sheet_id=?',(org,sheet['id']))}
            opening={w:x['opening'] for w,x in saved.items()}; cash_open,cash_close=sheet['cash_open'],sheet['cash_close']
        carried,carried_cash,unclosed=carried_balances(c,org,p,day)
        opening.update(carried)
        if carried_cash is not None: cash_open=carried_cash
        # The opening column exists only on the day the point opens. Afterwards the
        # previous closing is used silently; a wallet or cash box used for the first
        # time later on gets its one-time opening in a separate small table.
        first_day=not carried and carried_cash is None; late=[]
        def opening_cell(key,label,value,known):
            box=sheet_input(key,'رصيد الافتتاح '+label,value)
            if first_day: return [box]
            if not known: late.append([enc(label),box])
            return []
        rows=[]
        for w,name in opts:
            r=saved.get(w)
            rows.append([enc(name),*opening_cell(f'open_{w}',name,opening.get(w),w in carried),sheet_input(f'close_{w}','رصيد الإغلاق '+name,r['closing'] if r else None),sheet_input(f'profit_{w}','ربح اليوم '+name,r['profit'] if r else None)])
        rows.append(['الصندوق',*opening_cell('cash_open','الصندوق',cash_open,carried_cash is not None),sheet_input('cash_close','الصندوق عند الإغلاق',cash_close),'—'])
        summary=c.execute(SHEET_SQL+' AND s.id=? GROUP BY s.id,p.id',(org,sheet['id'])).fetchone() if sheet else None
        if summary: rows.append(['<strong>المجموع المحفوظ</strong>',*([money(int(summary['w_open'])+(cash_open or 0))] if first_day else []),money(int(summary['w_close'])+(cash_close or 0)) if sheet_closed(summary) else '—',money(summary['profit'])])
        stamp=f'آخر حفظ: {enc(sheet["editor"])} · {enc(sheet["updated"])} UTC' if sheet else 'لم يُحفظ بعد'
        if unclosed: b+='<div class="notice warn">اليوم السابق لم يُغلق بالكامل، لذلك يُحسب هذا اليوم من آخر رصيد معروف. عند إدخال الإغلاق الناقص يُصحح الحساب تلقائياً.</div>'
        if owner(u) and (x:=deposits_left_in_box(c,org,p)): b+='<div class="notice warn">'+transfer_notice(pn,x)+'</div>'
        b+=f'<form method="post" action="/register">{csrf(u)}<input type="hidden" name="point_id" value="{p}"><input type="hidden" name="day" value="{day}"><input type="hidden" name="version" value="{sheet["version"] if sheet else 0}">'
        b+=card(f'المحافظ والصندوق · {enc(pn)} · <bdi>{day}</bdi>','<div class="daily-grid">'+table(['المحفظة',*(['رصيد الافتتاح (Ouverture)'] if first_day else []),'رصيد الإغلاق (Fermeture)','ربح اليوم (Bénéfice)'],rows)+'</div>'+field('ملاحظة','<input name="note" maxlength="250" placeholder="اختياري" value="'+enc(sheet['note'] if sheet else '')+'">'),stamp+(' · رصيد الافتتاح يُكتب هذه المرة فقط عند افتتاح النقطة.' if first_day else ' · الافتتاح هو إغلاق اليوم السابق تلقائياً.')+' اترك المحفظة غير المستخدمة فارغة. لا تحسب الودائع في الصندوق؛ فهي مسجلة وحدها في <a href="/deposits">ودائع المؤسسة</a>.')
        if late: b+=card('أول استخدام','<div class="daily-grid">'+table(['المحفظة','رصيد الافتتاح (Ouverture)'],late)+'</div>','لم يُسجل لها رصيد من قبل. اكتب رصيد افتتاحها مرة واحدة عند بدء استخدامها، وإلا اتركها فارغة.')
        expenses=c.execute('SELECT name,amount FROM daily_sheet_expenses WHERE org_id=? AND sheet_id=? ORDER BY id',(org,sheet['id'])).fetchall() if sheet else []
        erows=[[f'<input name="expname_{n}" maxlength="120" placeholder="مثلاً: كهرباء" value="{enc(e[0] if e else "")}" aria-label="اسم المصروف {n}">',sheet_input(f'expamount_{n}',f'مبلغ المصروف {n}',e[1] if e else None)] for n,e in enumerate(list(expenses)+[None]*4,1)]
        if expenses: erows.append(['<strong>مجموع المصاريف</strong>',money(sum(e['amount'] for e in expenses))])
        b+=card('المصاريف اليومية','<div class="daily-grid">'+table(['اسم المصروف','المبلغ MRU'],erows)+'</div>','مصاريف هذه النقطة في هذا اليوم. لحذف مصروف امسح اسمه ومبلغه ثم احفظ، وتظهر أسطر إضافية بعد كل حفظ.')
        b+='<div class="submit register-save">'+button('حفظ التسجيل اليومي')+'</div></form>'
        if owner(u) and summary and sheet_closed(summary):
            change=int(summary['w_close'])+cash_close-int(summary['w_open'])-cash_open; spent=int(summary['expenses']); old=old_deposits_net(c,org,p,sheet); gross=change-old+spent; profit=int(summary['profit'])
            b+=card('مراجعة اليوم',table(['البيان','MRU'],[['تغير المحافظ والصندوق بين الافتتاح والإغلاق',money(change)],*([['ناقص ودائع كانت ضمن صندوق النقطة ذلك اليوم',money(old)]] if old else []),['زائد المصاريف المدفوعة',money(spent)],['الربح المحسوب من الأرصدة',money(gross)],['الربح المسجل',money(profit)],['<strong>الفرق</strong>','<strong>'+money(gross-profit)+'</strong>']]),'الفرق صفر يعني أن الأرصدة مطابقة للربح المسجل. المصاريف تُستعمل هنا لمطابقة الصندوق فقط ولا تُخصم من الربح. إضافة رأس مال أو سحبه تظهر كفرق.')
        if owner(u):
            history=c.execute(SHEET_SQL+' AND s.point_id=? GROUP BY s.id,p.id ORDER BY s.day DESC LIMIT 31',(org,p)).fetchall()
            b+=card('الأيام المسجلة',table(['اليوم']+SHEET_HEADERS,[[sheet_link(s)]+sheet_figures(s) for s in history]),'آخر 31 يوماً مسجلاً لهذه النقطة.')
    return page(u,'التسجيل اليومي',b,'تم حفظ التسجيل اليومي.' if q.get('saved')=='1' else '')

def day_details(c,org,p,label,active,day):
    """Read-only record of one point on one day, or None if nothing was recorded."""
    sheet=c.execute('SELECT s.*,u.name editor FROM daily_sheets s JOIN users u ON u.org_id=s.org_id AND u.id=s.updated_by WHERE s.org_id=? AND s.point_id=? AND s.day=?',(org,p,day)).fetchone()
    if not sheet: return None
    b=''
    carried,carried_cash,_=carried_balances(c,org,p,day); first_day=not carried and carried_cash is None
    items=sorted(c.execute('SELECT i.*,w.name,w.id FROM daily_sheet_items i JOIN wallets w ON w.org_id=i.org_id AND w.id=i.wallet_id WHERE i.org_id=? AND i.sheet_id=?',(org,sheet['id'])).fetchall(),key=wallet_order)
    def row(name,opening,closing,profit): return [name]+([opening] if first_day else [])+[closing,profit]
    rows=[row(enc(i['name']),money(i['opening']),optional_money(i['closing']),money(i['profit'])) for i in items]
    rows.append(row('الصندوق',optional_money(sheet['cash_open']),optional_money(sheet['cash_close']),'—'))
    total=c.execute(SHEET_SQL+' AND s.id=? GROUP BY s.id,p.id',(org,sheet['id'])).fetchone()
    rows.append(row('<strong>المجموع</strong>',money(int(total['w_open'])+(sheet['cash_open'] or 0)),money(int(total['w_close'])+sheet['cash_close']) if sheet_closed(total) else '—',money(total['profit'])))
    b+='<h3>المحافظ والصندوق '+sheet_status(total)+'</h3>'+table(row('المحفظة','رصيد الافتتاح','رصيد الإغلاق','ربح اليوم'),rows)
    expenses=c.execute('SELECT name,amount FROM daily_sheet_expenses WHERE org_id=? AND sheet_id=? ORDER BY id',(org,sheet['id'])).fetchall()
    b+='<h3>المصاريف</h3>'+(table(['اسم المصروف','المبلغ'],[[enc(e['name']),money(e['amount'])] for e in expenses]+[['<strong>المجموع</strong>',money(total['expenses'])]]) if expenses else '<p class="muted">لا توجد مصاريف.</p>')
    if sheet['note']: b+='<h3>ملاحظة</h3><p>'+enc(sheet['note'])+'</p>'
    if active: b+=f'<div class="actions"><a class="secondary" href="/register?point_id={p}&amp;day={day}">تعديل هذا اليوم</a></div>'
    return card(enc(label),f'<div class="day-details">{b}</div>',f'آخر حفظ: {enc(sheet["editor"])} · <bdi>{enc(sheet["updated"])}</bdi> UTC')

def day_deposits(persons):
    prows=[[f'<a href="/person/{r["id"]}">{enc(r["name"])}</a>',enc(r['phone'] or '—'),money(r['left_in']),money(r['taken']),money(r['before_day']+r['left_in']-r['taken'])] for r in persons]
    if prows: prows.append(['<strong>المجموع</strong>','']+[money(v) for v in (sum(r['left_in'] for r in persons),sum(r['taken'] for r in persons),sum(r['before_day']+r['left_in']-r['taken'] for r in persons))])
    return card('ودائع المؤسسة',table(['الاسم','الهاتف','ترك','أخذ','الباقي له نهاية اليوم'],prows),'لجميع النقاط معاً.')

@app.get('/days')
def days(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    org=u['org_id']; q=req.query_params
    with connect() as c:
        points=c.execute("SELECT id,name,active,kind FROM points WHERE org_id=? AND kind='point' ORDER BY active DESC,name",(org,)).fetchall()
        try:
            day=register_day(u,q.get('day')); chosen=int(q.get('point') or 0)
            if chosen and chosen not in [r['id'] for r in points]: raise ValueError('اختر نقطة خدمة صالحة.')
        except ValueError as e: return failure(u,str(e) if 'invalid literal' not in str(e) else 'اختر نقطة خدمة صالحة.')
        suffix=f'&amp;point={chosen}' if chosen else ''
        def step(value,text): return f'<a class="secondary" href="/days?day={value}{suffix}">{text}</a>'
        date=dt.date.fromisoformat(day)
        links=step((date-dt.timedelta(days=1)).isoformat(),'اليوم السابق')+(step((date+dt.timedelta(days=1)).isoformat(),'اليوم التالي') if day<today() else '')
        b=card('البحث بالتاريخ','<form method="get" action="/days" class="actions">'+field('اليوم',f'<input type="date" name="day" value="{day}" max="{today()}" required>')+field('النقطة',filter_select('point',[(r['id'],point_label(r)) for r in points],chosen or ''))+button('بحث')+'</form><div class="actions">'+links+'</div>')
        found=[x for x in (day_details(c,org,r['id'],point_label(r),r['active'],day) for r in points if chosen in (0,r['id'])) if x]
        # Deposits are the institution's: never shown under a single point.
        persons=[] if chosen else people_day(c,org,deposit_box_id(c,org),day)
        if persons and found or any(r['moves'] for r in persons): found.append(day_deposits(persons))
        b+=f'<h2 class="section-title">تفاصيل يوم <bdi>{day}</bdi></h2>'+(''.join(found) or '<section class="card"><div class="empty">لا يوجد تسجيل في هذا اليوم.</div></section>')
        recorded=c.execute(SHEET_SQL+(' AND s.point_id=?' if chosen else '')+' GROUP BY s.id,p.id ORDER BY s.day DESC,p.name LIMIT 60',(org,chosen) if chosen else (org,)).fetchall()
        b+=card('الأيام المسجلة',table(['اليوم','النقطة']+SHEET_HEADERS,[[f'<a href="/days?day={enc(s["day"])}{suffix}">{enc(s["day"])}</a>',enc(s['point'])]+sheet_figures(s) for s in recorded]),'آخر 60 تسجيلاً. اضغط على اليوم لعرض تفاصيله.')
    return page(u,'تفاصيل الأيام',b)

@app.post('/register')
async def register_post(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    f=await req.form()
    try:
        checked(u,f); request_id=val(f,'request_id',100)
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}',request_id): raise ValueError('معرف الطلب غير صالح.')
        def amount(key):
            raw=str(f.get(key,'')).strip()
            return cents(raw,True) if raw else None
        with transaction() as c:
            tenant_authorized(c,u); org=u['org_id']; p=point_id(c,u,f)
            if str(f.get('point_id',''))!=str(p): raise ValueError('النقطة غير مصرح بها.')
            day=register_day(u,val(f,'day',10)); target=f'/register?point_id={p}&day={day}&saved=1'
            sheet=c.execute('SELECT * FROM daily_sheets WHERE org_id=? AND point_id=? AND day=?',(org,p,day)).fetchone()
            if sheet and sheet['request_id']==request_id: return redirect(target)
            if str(f.get('version',''))!=str(sheet['version'] if sheet else 0): raise ValueError('حُفظ تسجيل هذا اليوم من جهاز آخر. أعد فتح الصفحة ثم أدخل تعديلك.')
            opts=dict(point_wallets(c,u,p)); items=[]; expenses=[]
            carried,carried_cash,_=carried_balances(c,org,p,day)
            for key in f.keys():
                if len(f.getlist(key))!=1: raise ValueError('حقل مكرر في النموذج.')
                # A page opened before deposits moved must not lose them silently.
                if re.match(r'(left|took|newname|newleft)_',key) and str(f[key]).strip(): raise ValueError('أصبحت الودائع تُسجل في صفحة «ودائع المؤسسة». أعد فتح صفحة التسجيل اليومي.')
                m=re.fullmatch(r'expname_([0-9]{1,3})',key)
                if m:
                    name=' '.join(val(f,key,120,False).split()); value=amount(f'expamount_{m[1]}')
                    if bool(name)!=bool(value): raise ValueError('أدخل اسم المصروف ومبلغه معاً.')
                    if name: expenses.append((int(m[1]),name,value))
                    continue
                m=re.fullmatch(r'(open|close|profit)_([0-9]+)',key)
                if not m: continue
                if int(m[2]) not in opts: raise ValueError('المحفظة غير صالحة.')
            for w,name in opts.items():
                values=[amount(f'{k}_{w}') for k in ('open','close','profit')]
                # A carried opening always wins over anything submitted.
                if w in carried: values[0]=carried[w]
                if values[0] is None and (values[1] is not None or values[2] is not None): raise ValueError(f'أدخل رصيد الافتتاح لمحفظة {name} (اكتب 0 إذا كان فارغاً).')
                items.append((w,*values))
            cash_open=amount('cash_open') if carried_cash is None else carried_cash; cash_close=amount('cash_close'); note=val(f,'note',250,False)
            if cash_open is None and cash_close is not None: raise ValueError('أدخل رصيد الصندوق عند الافتتاح (اكتب 0 إذا كان فارغاً).')
            has_figures=cash_open is not None or note or expenses or any(i[1] is not None for i in items)
            if not has_figures and not sheet: raise ValueError('أدخل مبلغاً واحداً على الأقل.')
            if has_figures or sheet:
                stamp=now()
                if sheet:
                    sid=sheet['id']; c.execute('UPDATE daily_sheets SET cash_open=?,cash_close=?,note=?,updated=?,updated_by=?,version=version+1,request_id=? WHERE id=? AND org_id=?',(cash_open,cash_close,note,stamp,u['id'],request_id,sid,org))
                else: sid=c.execute('INSERT INTO daily_sheets(org_id,point_id,day,cash_open,cash_close,note,created,updated,updated_by,request_id) VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING id',(org,p,day,cash_open,cash_close,note,stamp,stamp,u['id'],request_id)).fetchone()[0]
                for w,start,end,profit in items:
                    c.execute('DELETE FROM daily_sheet_items WHERE org_id=? AND sheet_id=? AND wallet_id=?',(org,sid,w))
                    if start is not None: c.execute('INSERT INTO daily_sheet_items(org_id,sheet_id,wallet_id,opening,closing,profit) VALUES(?,?,?,?,?,?)',(org,sid,w,start,end,profit))
                c.execute('DELETE FROM daily_sheet_expenses WHERE org_id=? AND sheet_id=?',(org,sid))
                for _,name,value in sorted(expenses): c.execute('INSERT INTO daily_sheet_expenses(org_id,sheet_id,name,amount) VALUES(?,?,?,?)',(org,sid,name,value))
                carry_forward(c,org,p,day)
        return redirect(target)
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر حفظ التسجيل اليومي.')

@app.get('/deposits')
def deposits(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    with connect() as c:
        b=field('الاسم الكامل لصاحب الوديعة',input_('name','الاسم كما هو في السجل'))+field('رقم الهاتف / معرف العميل',input_('phone','اختياري لكن يفضل لتفادي تشابه الأسماء',required=False))+field('المبلغ MRU',input_('amount','0.00','number'))+field('رقم مرجع أو ملاحظة',input_('note','اختياري',required=False))
        body=card('استلام وديعة باسم شخص',form(u,'/deposits',b,'تسجيل الوديعة'),'الوديعة للمؤسسة كلها: ليست إيراداً ولا تدخل في صندوق النقطة.')
        if owner(u):
            day=today()
            total,_,_,_=financial_report(c,u['org_id'],day)
            body=deposit_account_card(total,day)+body
            persons=c.execute("""SELECT a.id,a.name,a.phone,COALESCE(SUM(l.liability),0) balance,
                COALESCE(SUM(CASE WHEN COALESCE(o.kind,l.kind)='deposit' THEN l.liability ELSE 0 END),0) left_in,
                COALESCE(SUM(CASE WHEN COALESCE(o.kind,l.kind)='refund' THEN -l.liability ELSE 0 END),0) taken
                FROM people a LEFT JOIN ledger l ON l.person_id=a.id AND l.org_id=a.org_id LEFT JOIN ledger o ON o.org_id=l.org_id AND o.id=l.reversal_of
                WHERE a.org_id=? GROUP BY a.id ORDER BY a.name,a.phone""",(u['org_id'],)).fetchall()
            body+=card('أرصدة أصحاب الودائع',table(['الاسم','الهاتف/المعرف','مجموع ما ترك','مجموع ما أخذ','الباقي له','كشف الحساب'],[[enc(r['name']),enc(r['phone']),money(r['left_in']),money(r['taken']),money(r['balance']),f'<a href="/person/{r["id"]}">عرض</a>'] for r in persons]))
            body+=card('صرف وديعة لصاحبها',form(u,'/refund',field('حساب صاحب الوديعة',select('person_id',[(r['id'],f'{r["name"]} — {r["phone"] or "بدون معرف"} — {money(r["balance"])}') for r in persons if r['balance']>0],'اختر صاحب الوديعة'))+field('المبلغ MRU',input_('amount','0.00','number'))+field('مرجع الصرف / السبب',input_('note','مرجع إثبات الصرف')),'صرف الوديعة'),'لمسؤول المؤسسة فقط؛ يُخصم المبلغ من ودائع المؤسسة ولا يمس صندوق أي نقطة.')
            box=deposit_box_id(c,u['org_id'])
            moves=get_ledger(c,u,{'point':box},100) if box else []
            def fix(r): return 'معكوسة' if r['reversed_by'] else 'عكس #'+str(r['reversal_of']) if r['reversal_of'] else f'<a class="danger-link" href="/reverse/{r["id"]}">تصحيح</a>'
            body+=card('سجل الودائع',table(['الرقم','التاريخ UTC','الشخص','ترك','أخذ','سجلها','ملاحظة','التصحيح'],[[f'<a href="/receipt/{r["id"]}">#{r["id"]}</a>',enc(r['created']),enc(r['person']),money(r['liability']) if r['liability']>0 else '—',money(-r['liability']) if r['liability']<0 else '—',enc(r['worker']),enc(r['note']),fix(r)] for r in moves]),'آخر 100 حركة. سجل خاص بالمؤسسة، منفصل عن النقاط.')
    return page(u,'ودائع المؤسسة',body)

@app.post('/deposits')
async def deposit_post(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    f=await req.form()
    try:
        checked(u,f); name=' '.join(val(f,'name',120).split()); phone=val(f,'phone',60,False); amount=cents(f.get('amount'))
        with transaction() as c:
            tenant_authorized(c,u); p=deposit_box(c,u['org_id']); rid=val(f,'request_id'); existing=c.execute('SELECT id,user_id FROM ledger WHERE org_id=? AND request_id=?',(u['org_id'],rid)).fetchone()
            if existing:
                if existing['user_id']!=u['id']: raise ValueError('طلب غير صالح.')
                n=existing['id']
            else:
                person=person_id(c,u['org_id'],p,name,phone)
                n=post(c,u,p,'deposit',amount,person=person,note=val(f,'note',250,False),request_id=rid)
        return redirect('/receipt/'+str(n))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر تسجيل الوديعة.')

@app.post('/refund')
async def refund(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    f=await req.form()
    try:
        checked(u,f); person=int(f.get('person_id',0))
        with transaction() as c:
            a=c.execute('SELECT * FROM people WHERE id=? AND org_id=?',(person,u['org_id'])).fetchone()
            if not a: raise ValueError('الحساب غير موجود.')
            n=post(c,u,a['point_id'],'refund',cents(f.get('amount')),person=person,note=val(f,'note',250),request_id=val(f,'request_id'))
        return redirect('/receipt/'+str(n))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر الرد.')

@app.get('/person/{pid}')
def person_view(req:Request,pid:int):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    with connect() as c:
        p=c.execute('SELECT a.*,p.name point FROM people a JOIN points p ON p.id=a.point_id WHERE a.id=? AND a.org_id=?',(pid,u['org_id'])).fetchone()
        if not p: return failure(u,'الحساب غير موجود.')
        rows=c.execute('SELECT * FROM ledger WHERE org_id=? AND person_id=? ORDER BY id DESC',(u['org_id'],pid)).fetchall()
        b=card(enc(p['name']),f'<div class="balance">{money(sum(r["liability"] for r in rows))} MRU</div><p>{enc(p["phone"])}</p>')+card('كشف حساب الوديعة',table(['رقم','العملية','المبلغ','تغير الالتزام','التاريخ','ملاحظة'],[[r['id'],KINDS.get(r['kind'],r['kind']),money(r['amount']),money(r['liability']),r['created'],enc(r['note'])] for r in rows]))
    return page(u,'حساب صاحب الوديعة',b)

@app.get('/my-work')
def my_work(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    try: pg=max(1,min(1000000,int(req.query_params.get('page','1'))))
    except ValueError: pg=1
    with connect() as c:
        total=c.execute('SELECT COUNT(*) FROM ledger WHERE org_id=? AND user_id=?',(u['org_id'],u['id'])).fetchone()[0]
        maxpg=max(1,(total+49)//50); pg=min(pg,maxpg)
        rows=c.execute('SELECT l.*,w.name wallet,a.name person FROM ledger l LEFT JOIN wallets w ON w.id=l.wallet_id AND w.org_id=l.org_id LEFT JOIN people a ON a.id=l.person_id AND a.org_id=l.org_id WHERE l.org_id=? AND l.user_id=? ORDER BY l.id DESC LIMIT 50 OFFSET ?',(u['org_id'],u['id'],(pg-1)*50)).fetchall()
        links='<div class="actions">'+(f'<a class="secondary" href="/my-work?page={pg-1}">السابق</a>' if pg>1 else '')+f'<span class="muted">صفحة {pg} من {maxpg} · {total} عملية</span>'+(f'<a class="secondary" href="/my-work?page={pg+1}">التالي</a>' if pg<maxpg else '')+'</div>'
        body=card('عملياتي المسجلة',table(['الرقم','التاريخ UTC','النوع','المحفظة / صاحب الوديعة','المبلغ','العمولة'],[[f'<a href="/receipt/{r["id"]}">#{r["id"]}</a>',enc(r['created']),KINDS[r['kind']],enc(r['wallet'] or r['person'] or '—'),money(r['amount']),money(r['fee'])] for r in rows])+links,'السجل الخاص بحسابك فقط.')
    return page(u,'عملياتي الخاصة',body)

@app.get('/account')
def account(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    b=card('بيانات الحساب',table(['البيان','القيمة'],[['المؤسسة',enc(u['org_name'])],['رمز المؤسسة',enc(u['org_code'])],['المستخدم',enc(u['username'])],['الاسم',enc(u['name'])]]))
    b+=card('تغيير كلمة المرور',form(u,'/account',field('كلمة المرور الحالية',input_('current_password',type_='password'))+field('كلمة المرور الجديدة (12 حرفاً على الأقل)',input_('password',type_='password'))+field('تأكيد كلمة المرور',input_('confirm',type_='password')),'حفظ وتسجيل الخروج'))
    return page(u,'حسابي',b)

@app.post('/account')
async def account_post(req:Request):
    u=current(req)
    if not u: return redirect('/login')
    f=await req.form()
    try:
        checked(u,f); pw=val(f,'password',256)
        if len(pw)<12 or pw!=str(f.get('confirm','')): raise ValueError('كلمتا المرور غير متطابقتين أو أقل من 12 حرفاً.')
        if not verify(str(f.get('current_password',''))[:1024],u['password']): raise ValueError('كلمة المرور الحالية غير صحيحة.')
        with transaction() as c:
            tenant_authorized(c,u)
            c.execute('UPDATE users SET password=? WHERE id=? AND org_id=?',(password_hash(pw),u['id'],u['org_id'])); c.execute('DELETE FROM sessions WHERE user_id=?',(u['id'],))
        r=redirect('/login'); r.delete_cookie('cp_session'); return r
    except ValueError as e: return failure(u,str(e))

@app.get('/receipt/{rid}')
def receipt(req:Request,rid:int):
    u=current(req)
    if not u: return redirect('/login')
    with connect() as c:
        r=c.execute('SELECT l.*,p.name point,w.name wallet,a.name person,u.name worker FROM ledger l JOIN points p ON p.id=l.point_id JOIN users u ON u.id=l.user_id LEFT JOIN wallets w ON w.id=l.wallet_id LEFT JOIN people a ON a.id=l.person_id WHERE l.id=? AND l.org_id=?',(rid,u['org_id'])).fetchone()
        if not r or (not owner(u) and r['user_id']!=u['id']): return forbidden(u)
        b='<div class="receipt"><div class="ok">✓</div><h2>تم تسجيل العملية</h2><div class="receipt-number">#'+str(rid)+'</div><div class="balance">'+money(r['amount'])+' MRU</div>'+table(['البيان','القيمة'],[['نوع العملية',KINDS[r['kind']]],['النقطة',enc(r['point'])],['المحفظة',enc(r['wallet'] or '—')],['صاحب الوديعة',enc(r['person'] or '—')],['تغير العمولة',money(r['revenue'])],['التاريخ UTC',enc(r['created'])],['الموظف',enc(r['worker'])],['المرجع',enc(r['reference'])],['الملاحظة',enc(r['note'])]])+'<div class="actions">'+('<a class="secondary" href="/entry">معاملة جديدة</a>' if u['tx_enabled'] else '<a class="secondary" href="/register">التسجيل اليومي</a>')+'<a class="secondary" href="/deposits">وديعة جديدة</a></div></div>'
        item=c.execute('SELECT * FROM daily_batch_items WHERE org_id=? AND ledger_id=?',(u['org_id'],r['reversal_of'] or rid)).fetchone()
        if item:
            sign=-1 if r['reversal_of'] else 1
            b+=card('تفاصيل الدفعة اليومية',table(['السحب MRU','الإيداع MRU','رابط الدفعة'],[[money(sign*item['withdrawal_total']),money(sign*item['deposit_total']),f'<a href="/daily/receipt/{item["batch_id"]}">عرض الدفعة</a>']]))
    return page(u,'إيصال داخلي',card('إيصال تسجيل داخلي',b,'هذا إثبات تسجيل داخل النظام وليس إيصالاً صادراً عن مزود المحفظة.'))

@app.get('/funding')
def funding(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    if not u['tx_enabled']: return failure(u,TX_OFF)
    with connect() as c:
        try: p,top,fixed=point_picker(c,u,'/funding',req.query_params.get('point_id'))
        except ValueError as e: return failure(u,'اختر نقطة نشطة.' if 'invalid literal' in str(e) else str(e))
        b=fixed+field('نوع التمويل',select('kind',[(k,KINDS[k]) for k in ('cash_add','cash_remove','wallet_add','wallet_remove','cash_to_wallet','wallet_to_cash')]))+field('المحفظة (للعمليات الإلكترونية)', '<select name="wallet_id"><option value="">غير مطلوبة للصندوق</option>'+''.join(f'<option value="{i}">{enc(n)}</option>' for i,n in point_wallets(c,u,p))+'</select>')+field('المبلغ MRU',input_('amount','0.00','number'))+field('السبب / المرجع',input_('note','رصيد افتتاحي أو تسوية موثقة'))
        return page(u,'تمويل الصناديق والمحافظ',top+card('تسجيل رصيد أو حركة تمويل',form(u,'/funding',b,'تسجيل التمويل'),'استخدم التمويل لإدخال الأرصدة الافتتاحية. التمويل ليس إيراداً، والنقل بين الصندوق والمحفظة لا يغير إجمالي السيولة.'))

@app.post('/funding')
async def funding_post(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    f=await req.form()
    try:
        checked(u,f); kind=val(f,'kind')
        if kind not in ('cash_add','cash_remove','wallet_add','wallet_remove','cash_to_wallet','wallet_to_cash'): raise ValueError('نوع التمويل غير صالح.')
        w=int(f['wallet_id']) if f.get('wallet_id') and kind not in ('cash_add','cash_remove') else None
        with transaction() as c:
            tx_required(c,u); n=post(c,u,point_id(c,u,f),kind,cents(f.get('amount')),w=w,note=val(f,'note',250),request_id=val(f,'request_id'))
        return redirect('/receipt/'+str(n))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر تسجيل التمويل.')

@app.get('/management')
def management(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    with connect() as c:
        b='<div class="two">'+card('إضافة نقطة خدمة',form(u,'/management', '<input type="hidden" name="action" value="point">'+field('اسم النقطة',input_('name','مثلاً: تسلم زينه'))+wallet_checks(active_wallets(c,u)),'إضافة النقطة'),'اختر المحافظ الموجودة في هذه النقطة.')+card('إضافة نوع محفظة',form(u,'/management','<input type="hidden" name="action" value="wallet">'+field('اسم المحفظة',input_('name','اسم الخدمة')),'إضافة المحفظة'))+'</div>'
        b+=card('إنشاء حساب عامل',form(u,'/management','<input type="hidden" name="action" value="worker">'+field('الاسم الكامل',input_('name'))+field('اسم المستخدم',input_('username'))+field('كلمة المرور (12 حرفاً على الأقل)',input_('password',type_='password'))+field('النقطة',select('point_id',active_points(c,u),'اختر النقطة')),'إنشاء الحساب'))
        users=c.execute('SELECT u.id,u.name,u.username,u.active,p.name point FROM users u LEFT JOIN points p ON p.id=u.point_id WHERE u.org_id=? AND role=\'worker\' ORDER BY u.name',(u['org_id'],)).fetchall()
        rows=[]
        for r in users:
            toggle=f'<form method="post" action="/management" class="inline">{csrf(u)}<input type="hidden" name="action" value="toggle"><input type="hidden" name="user_id" value="{r["id"]}"><button class="secondary">'+('تعطيل' if r['active'] else 'تفعيل')+'</button></form>'
            rows.append([enc(r['name']),enc(r['username']),enc(r['point']),('نشط' if r['active'] else 'معطل'),toggle])
        b+=card('حسابات العمال',table(['الاسم','المستخدم','النقطة','الحالة','الإجراء'],rows))
        b+=card('إعادة تعيين كلمة مرور العامل',form(u,'/management','<input type="hidden" name="action" value="reset">'+field('العامل',select('user_id',[(r['id'],r['name']+' — '+r['username']) for r in users],'اختر العامل'))+field('كلمة المرور الجديدة (12 حرفاً على الأقل)',input_('password',type_='password')),'تغيير كلمة المرور'))
        prows=[[enc(n),enc('، '.join(x for _,x in point_wallets(c,u,i))),f'<a href="/point/{i}/wallets">المحافظ</a> · <a class="danger-link" href="/point/{i}/delete">حذف</a>'] for i,n in active_points(c,u)]
        for r in c.execute("SELECT id,name FROM points WHERE org_id=? AND active=0 AND kind='point' ORDER BY name",(u['org_id'],)):
            prows.append([enc(r['name'])+' <span class="muted">(محذوفة)</span>','—',f'<form method="post" action="/management" class="inline">{csrf(u)}<input type="hidden" name="action" value="point_restore"><input type="hidden" name="id" value="{r["id"]}"><button class="secondary">استرجاع</button></form>'])
        on=u['tx_enabled']
        b+=card('تسجيل المعاملات (اختياري)',f'<p>الحالة: <b>{"مفعّل" if on else "مخفي"}</b></p><form method="post" action="/management">{csrf(u)}<input type="hidden" name="action" value="transactions"><input type="hidden" name="enabled" value="{0 if on else 1}">'+button('إخفاء تسجيل المعاملات' if on else 'تفعيل تسجيل المعاملات')+'</form>','يضيف صفحات المعاملات الفردية والإدخال المجمع وتمويل الصناديق للمسؤول والعمال. الإخفاء لا يحذف أي عملية سابقة.')
        b+=card('النقاط ومحافظها',table(['النقطة','محافظها','الإجراء'],prows))+card('أنواع المحافظ في المؤسسة','<p>'+enc('، '.join(n for _,n in active_wallets(c,u)))+'</p>','بعد إضافة نوع جديد، أضفه إلى النقاط التي تستعمله من رابط «المحافظ».')
    return page(u,'الإدارة',b,req.query_params.get('msg',''))

def point_usage(c,org,p):
    workers=c.execute('SELECT COUNT(*) FROM users WHERE org_id=? AND point_id=? AND active=1',(org,p)).fetchone()[0]
    used=any(c.execute(f'SELECT 1 FROM {t} WHERE org_id=? AND point_id=? LIMIT 1',(org,p)).fetchone() for t in ('ledger','users','daily_batches','daily_sheets','deposit_origins'))
    return workers,used

def delete_point(c,u,p):
    # Financial history must survive, so a point that was ever used is only
    # deactivated; one with no records at all is really removed.
    org=u['org_id']
    if not c.execute('SELECT 1 FROM points WHERE id=? AND org_id=? AND active=1',(p,org)).fetchone(): raise ValueError('النقطة غير موجودة.')
    _,used=point_usage(c,org,p)
    if not used: c.execute('DELETE FROM points WHERE id=? AND org_id=?',(p,org)); return
    c.execute('DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE org_id=? AND point_id=?)',(org,p))
    c.execute('UPDATE users SET active=0 WHERE org_id=? AND point_id=?',(org,p))
    c.execute('UPDATE points SET active=0 WHERE id=? AND org_id=?',(p,org))

@app.get('/point/{pid}/delete')
def point_delete_form(req:Request,pid:int):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    with connect() as c:
        r=c.execute('SELECT name FROM points WHERE id=? AND org_id=? AND active=1',(pid,u['org_id'])).fetchone()
        if not r: return failure(u,'النقطة غير موجودة.')
        workers,used=point_usage(c,u['org_id'],pid); held=sum(point_capital(c,u['org_id'],pid))
    text='تختفي النقطة من القوائم وتبقى سجلاتها السابقة محفوظة، ويمكن استرجاعها لاحقاً.' if used else 'لا توجد سجلات لهذه النقطة، وستُحذف نهائياً.'
    if workers: text+=f' سيُعطّل حساب العمال المرتبطين بها ({workers}).'
    if held: text+=f' رأس مالها المسجل {money(held)} MRU لن يُحسب بعد الحذف ضمن رأس مال المؤسسة.'
    b=f'<p>{text}</p>'+form(u,'/management',f'<input type="hidden" name="action" value="point_delete"><input type="hidden" name="id" value="{pid}">','تأكيد الحذف')
    return page(u,'حذف نقطة',card('حذف النقطة: '+enc(r['name']),b)+'<a class="secondary" href="/management">رجوع</a>')

@app.get('/point/{pid}/wallets')
def point_wallets_form(req:Request,pid:int):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    with connect() as c:
        r=c.execute('SELECT name FROM points WHERE id=? AND org_id=? AND active=1',(pid,u['org_id'])).fetchone()
        if not r: return failure(u,'النقطة غير موجودة.')
        b=form(u,'/management',f'<input type="hidden" name="action" value="point_wallets"><input type="hidden" name="id" value="{pid}">'+wallet_checks(active_wallets(c,u),{i for i,_ in point_wallets(c,u,pid)}),'حفظ المحافظ')
    return page(u,'محافظ النقطة',card('محافظ النقطة: '+enc(r['name']),b,'لا يمكن إزالة محفظة رصيدها ليس صفراً.')+'<a class="secondary" href="/management">رجوع</a>')

@app.post('/management')
async def manage_post(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    f=await req.form()
    try:
        checked(u,f); action=val(f,'action')
        with transaction() as c:
            tenant_authorized(c,u)
            if action=='point':
                name=val(f,'name',100); old=c.execute("SELECT id,active FROM points WHERE org_id=? AND name=? AND kind='point'",(u['org_id'],name)).fetchone()
                if old and old['active']: raise ValueError('النقطة موجودة مسبقاً.')
                if old: p=old['id']; c.execute('UPDATE points SET active=1 WHERE id=? AND org_id=?',(p,u['org_id']))
                else: p=c.execute('INSERT INTO points(org_id,name) VALUES(?,?) RETURNING id',(u['org_id'],name)).fetchone()[0]
                set_point_wallets(c,u,p,f)
            elif action=='point_wallets':
                p=int(f.get('id',0))
                if not c.execute('SELECT 1 FROM points WHERE id=? AND org_id=? AND active=1',(p,u['org_id'])).fetchone(): raise ValueError('النقطة غير موجودة.')
                set_point_wallets(c,u,p,f)
            elif action=='point_restore':
                if not c.execute("UPDATE points SET active=1 WHERE id=? AND org_id=? AND kind='point' RETURNING id",(int(f.get('id',0)),u['org_id'])).fetchone(): raise ValueError('النقطة غير موجودة.')
            elif action=='point_delete': delete_point(c,u,int(f.get('id',0)))
            elif action=='transactions':
                if f.get('enabled') not in ('0','1'): raise ValueError('الإجراء غير صالح.')
                c.execute('UPDATE organizations SET tx_enabled=? WHERE id=?',(int(f['enabled']),u['org_id']))
            elif action=='wallet':
                name=val(f,'name',100)
                if c.execute('SELECT 1 FROM wallets WHERE org_id=? AND LOWER(TRIM(name))=LOWER(?)',(u['org_id'],name)).fetchone(): raise ValueError('المحفظة موجودة مسبقاً.')
                c.execute('INSERT INTO wallets(org_id,name) VALUES(?,?)',(u['org_id'],name))
            elif action=='worker':
                username=val(f,'username',60); pw=val(f,'password',256)
                if not re.fullmatch(r'[A-Za-z0-9_.-]{3,60}',username) or len(pw)<12: raise ValueError('اسم المستخدم باللاتينية وكلمة المرور 12 حرفاً على الأقل.')
                p=point_id(c,u,f); c.execute('INSERT INTO users(org_id,username,name,password,role,point_id) VALUES(?,?,?,?,?,?)',(u['org_id'],username,val(f,'name',100),password_hash(pw),'worker',p))
            elif action in ('toggle','reset'):
                uid=int(f.get('user_id',0)); r=c.execute('SELECT * FROM users WHERE id=? AND org_id=? AND role=\'worker\'',(uid,u['org_id'])).fetchone()
                if not r: raise ValueError('العامل غير موجود.')
                if action=='toggle' and not r['active'] and not c.execute('SELECT 1 FROM points WHERE id=? AND org_id=? AND active=1',(r['point_id'],u['org_id'])).fetchone(): raise ValueError('نقطة هذا العامل محذوفة. استرجع النقطة أولاً.')
                if action=='toggle': c.execute('UPDATE users SET active=1-active WHERE id=?',(uid,))
                else:
                    pw=val(f,'password',256)
                    if len(pw)<12: raise ValueError('كلمة المرور 12 حرفاً على الأقل.')
                    c.execute('UPDATE users SET password=? WHERE id=?',(password_hash(pw),uid))
                c.execute('DELETE FROM sessions WHERE user_id=?',(uid,))
            else: raise ValueError('الإجراء غير صالح.')
        return redirect('/management')
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'القيمة موجودة مسبقاً أو غير صالحة.')

def get_ledger(c,u,params,limit=None):
    sql='''SELECT l.*,p.name point,w.name wallet,a.name person,u.name worker,
        (SELECT id FROM ledger WHERE reversal_of=l.id) reversed_by,
        item.batch_id,
        CASE WHEN l.reversal_of IS NULL THEN item.deposit_total ELSE -item.deposit_total END aggregate_in,
        CASE WHEN l.reversal_of IS NULL THEN item.withdrawal_total ELSE -item.withdrawal_total END aggregate_out
        FROM ledger l JOIN points p ON p.id=l.point_id JOIN users u ON u.id=l.user_id LEFT JOIN wallets w ON w.id=l.wallet_id LEFT JOIN people a ON a.id=l.person_id
        LEFT JOIN daily_batch_items item ON item.org_id=l.org_id AND item.ledger_id=COALESCE(l.reversal_of,l.id)
        WHERE l.org_id=?'''; args=[u['org_id']]
    for key,col in [('point','l.point_id'),('wallet','l.wallet_id'),('worker','l.user_id')]:
        if params.get(key): sql+=' AND '+col+'=?'; args.append(int(params[key]))
    for key,op in [('from','>='),('to','<=')]:
        if params.get(key):
            d=dt.date.fromisoformat(params[key]); sql+=' AND substr(l.created,1,10)'+op+'?'; args.append(str(d))
    sql+=' ORDER BY l.id DESC'
    if limit: sql+=' LIMIT ?';args.append(limit)
    return c.execute(sql,args).fetchall()

def filter_select(name,items,cur): return '<select name="'+name+'"><option value="">الكل</option>'+''.join(f'<option value="{i}"'+(' selected' if str(i)==str(cur) else '')+f'>{enc(n)}</option>' for i,n in items)+'</select>'

@app.get('/ledger')
def ledger(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    q=req.query_params
    try:
        with connect() as c:
            workers=[(r['id'],r['name']) for r in c.execute('SELECT id,name FROM users WHERE org_id=? ORDER BY name',(u['org_id'],))]
            filters='<form method="get" action="/ledger"><div class="form-grid">'+field('النقطة',filter_select('point',all_points(c,u),q.get('point')))+field('المحفظة',filter_select('wallet',point_wallets(c,u,int(q.get('point') or 0)),q.get('wallet')))+field('المستخدم',filter_select('worker',workers,q.get('worker')))+field('من تاريخ',f'<input name="from" type="date" value="{enc(q.get("from",""))}">')+field('إلى تاريخ',f'<input name="to" type="date" value="{enc(q.get("to",""))}">')+'</div><div class="submit">'+button('تصفية')+'</div></form>'
            rows=get_ledger(c,u,q,500)
            rr=[]
            for r in rows:
                link=f'<a href="/receipt/{r["id"]}">#{r["id"]}</a>'
                rev='معكوسة' if r['reversed_by'] else ('عكس #'+str(r['reversal_of']) if r['reversal_of'] else f'<a class="danger-link" href="/reverse/{r["id"]}">تصحيح</a>')
                rr.append([link,enc(r['created']),enc(r['point']),enc(r['worker']),KINDS[r['kind']],enc(r['wallet'] or r['person'] or '—'),money(r['amount']),money(r['revenue']),money(r['cash']),money(r['float']),money(r['liability']),rev])
            from urllib.parse import urlencode
            b=card('تصفية السجل',filters)+card('سجل الحركات المالية',f'<div class="actions"><a class="secondary" href="/export?{enc(urlencode(list(q.multi_items())))}">تصدير CSV إلى Excel</a><span class="muted">عرض آخر 500 نتيجة · التصدير يشمل جميع النتائج</span></div>'+table(['الرقم','التاريخ UTC','النقطة','المستخدم','النوع','المحفظة / الشخص','المبلغ','تغير العمولة','تغير الصندوق','تغير المحفظة','تغير الالتزام','التصحيح'],rr))
        return page(u,'سجل العمليات',b)
    except ValueError: return failure(u,'فلتر غير صالح.')

def csv_safe(x):
    x=str(x or '')
    return "'"+x if x.lstrip().startswith(('=','+','-','@')) else x

@app.get('/export')
def export(req:Request):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    try:
        with connect() as c: rows=get_ledger(c,u,req.query_params)
    except ValueError: return failure(u,'فلتر غير صالح.')
    out=io.StringIO(); w=csv.writer(out); w.writerow(['ID','UTC','Point','Worker','Type','Wallet','Person','Amount_MRU','Original_fee_cash_MRU','Cash_delta','Wallet_delta','Liability_delta','Commission_delta','Reference','Note','Reversal_of','Daily_batch_id','Daily_deposit_MRU','Daily_withdrawal_MRU'])
    for r in rows:
        w.writerow([r['id'],r['created'],csv_safe(r['point']),csv_safe(r['worker']),r['kind'],csv_safe(r['wallet']),csv_safe(r['person']),str(Decimal(r['amount'])/100),str(Decimal(r['fee'])/100),str(Decimal(r['cash'])/100),str(Decimal(r['float'])/100),str(Decimal(r['liability'])/100),str(Decimal(r['revenue'])/100),csv_safe(r['reference']),csv_safe(r['note']),r['reversal_of'] or '',r['batch_id'] or '',str(Decimal(r['aggregate_in'])/100) if r['aggregate_in'] is not None else '',str(Decimal(r['aggregate_out'])/100) if r['aggregate_out'] is not None else ''])
    return StreamingResponse(iter([out.getvalue().encode('utf-8-sig')]),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=cashpoint_ledger.csv','Cache-Control':'no-store'})

@app.get('/reverse/{rid}')
def reverse_form(req:Request,rid:int):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    with connect() as c:
        r=c.execute('SELECT * FROM ledger WHERE id=? AND org_id=?',(rid,u['org_id'])).fetchone()
        if not r or r['reversal_of'] or c.execute('SELECT 1 FROM ledger WHERE reversal_of=? AND org_id=?',(rid,u['org_id'])).fetchone(): return failure(u,'لا يمكن تصحيح هذه العملية.')
        b=card('تصحيح عملية مسجلة',f'<p>العملية #{rid} — {KINDS[r["kind"]]} — {money(r["amount"])} MRU. سيُضاف قيد عكسي دون حذف القيد الأصلي، بشرط توفر الأرصدة.</p>'+form(u,f'/reverse/{rid}',field('سبب التصحيح',input_('note','اكتب السبب')),'تأكيد القيد العكسي'))
    return page(u,'تصحيح عملية',b)

@app.post('/reverse/{rid}')
async def reverse_post(req:Request,rid:int):
    u=current(req)
    if not owner(u): return forbidden(u) if u else redirect('/login')
    f=await req.form()
    try:
        checked(u,f)
        with transaction() as c:
            r=c.execute('SELECT * FROM ledger WHERE id=? AND org_id=?',(rid,u['org_id'])).fetchone()
            if not r or r['reversal_of'] or c.execute('SELECT 1 FROM ledger WHERE reversal_of=? AND org_id=?',(rid,u['org_id'])).fetchone(): raise ValueError('العملية غير قابلة للعكس.')
            n=post(c,u,r['point_id'],'reverse',r['amount'],r['fee'],r['wallet_id'],r['person_id'],note=val(f,'note',250),request_id=val(f,'request_id'),reversal=r)
        return redirect('/receipt/'+str(n))
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return failure(u,str(e) if isinstance(e,ValueError) else 'تعذر عكس العملية.')

# Platform administration: separate identity, cookies, sessions and authorization.
def platform_current(req):
    raw=req.cookies.get('cp_platform_session','')
    if not raw: return None
    with connect() as c:
        return c.execute("SELECT a.*, 'platform' AS role, 'CashPoint Manager' AS org_name, 'إدارة الاشتراكات' AS org_code, s.csrf,s.token FROM platform_sessions s JOIN platform_admins a ON a.id=s.admin_id WHERE s.token=? AND s.expires>? AND a.active=1",(hashlib.sha256(raw.encode()).hexdigest(),int(time.time()))).fetchone()

def platform_authorized(c,u):
    if not c.execute('SELECT 1 FROM platform_sessions s JOIN platform_admins a ON a.id=s.admin_id WHERE s.token=? AND s.admin_id=? AND s.expires>? AND a.active=1',(u['token'],u['id'],int(time.time()))).fetchone(): raise ValueError('انتهت جلسة مدير المنصة.')

def platform_error(u,msg,status=400):
    return page(u,'تعذر تنفيذ الإجراء',f'<section class="card"><p>{enc(msg)}</p><a class="secondary" href="/platform">العودة إلى المؤسسات</a></section>',status=status)

def status_badge(o):
    state=effective_status(o)
    return f'<span class="status-badge {state}">{STATUS_LABELS[state]}</span>'

@app.get('/platform/login')
def platform_login(req:Request):
    if platform_current(req): return redirect('/platform')
    token=secrets.token_urlsafe(32)
    b='<section class="login-card"><div class="brand"><span class="logo">C</span><span>CashPoint Manager<small>إدارة المنصة</small></span></div><h1>دخول مدير المنصة</h1><p>حساب خاص بإدارة المؤسسات والاشتراكات.</p><form method="post" action="/platform/login"><input type="hidden" name="platform_csrf" value="'+token+'">'+field('اسم المستخدم','<input name="username" autocomplete="username" required>')+field('كلمة المرور','<input name="password" type="password" autocomplete="current-password" required>')+button('دخول لوحة الإدارة')+'</form><div class="signup-link"><a href="/login">دخول المؤسسات والعمال</a></div></section>'
    r=page(None,'دخول مدير المنصة',b); r.set_cookie('cp_platform_login',token,httponly=True,secure=SECURE,samesite='strict',max_age=600,path='/platform'); return r

@app.post('/platform/login')
async def platform_login_post(req:Request):
    f=await req.form(); token=req.cookies.get('cp_platform_login','')
    if not token or not hmac.compare_digest(token,str(f.get('platform_csrf',''))): return redirect('/platform/login')
    username=str(f.get('username',''))[:100].strip(); password=str(f.get('password',''))[:1024]; key='platform-ip:'+(req.client.host if req.client else 'unknown'); t=int(time.time())
    with transaction() as c:
        a=c.execute('SELECT * FROM login_attempts WHERE key=?',(key,)).fetchone()
        if a and a['until']>t and a['count']>=8: return page(None,'الدخول مؤجل','<section class="login-card">حاول مرة أخرى بعد 15 دقيقة.</section>',status=429)
        u=c.execute('SELECT * FROM platform_admins WHERE LOWER(username)=LOWER(?) AND active=1',(username,)).fetchone()
        ok=verify(password,u['password'] if u else '0'*32+'$'+'0'*64)
        if not u or not ok:
            count=a['count']+1 if a and a['until']>t else 1; until=a['until'] if a and a['until']>t else t+900
            c.execute('INSERT INTO login_attempts VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET count=excluded.count,until=excluded.until',(key,count,until))
            return page(None,'تعذر الدخول','<section class="login-card"><h2>بيانات الدخول غير صحيحة</h2><a class="secondary" href="/platform/login">حاول مجدداً</a></section>',status=401)
        c.execute('DELETE FROM login_attempts WHERE key=?',(key,)); c.execute('DELETE FROM platform_sessions WHERE expires<?',(t,))
        raw=secrets.token_urlsafe(32); c.execute('INSERT INTO platform_sessions VALUES(?,?,?,?)',(hashlib.sha256(raw.encode()).hexdigest(),u['id'],secrets.token_urlsafe(32),t+4*3600))
    r=redirect('/platform'); r.set_cookie('cp_platform_session',raw,httponly=True,secure=SECURE,samesite='strict',max_age=4*3600,path='/platform'); r.delete_cookie('cp_platform_login',path='/platform'); return r

@app.post('/platform/logout')
async def platform_logout(req:Request):
    u=platform_current(req)
    if u:
        try: checked(u,await req.form())
        except ValueError: return platform_error(u,'طلب غير صالح.',403)
        with transaction() as c: c.execute('DELETE FROM platform_sessions WHERE token=?',(u['token'],))
    r=redirect('/platform/login'); r.delete_cookie('cp_platform_session',path='/platform'); return r

@app.get('/platform')
def platform_dashboard(req:Request):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    q=str(req.query_params.get('q',''))[:100].strip(); state_filter=req.query_params.get('state','')
    with connect() as c:
        orgs=c.execute("SELECT o.*, (SELECT name FROM users WHERE org_id=o.id AND role='owner' LIMIT 1) AS owner_name, (SELECT username FROM users WHERE org_id=o.id AND role='owner' LIMIT 1) AS owner_login, (SELECT COUNT(*) FROM users WHERE org_id=o.id AND role='worker') AS workers FROM organizations o ORDER BY o.id DESC").fetchall()
        counts={k:0 for k in STATUS_LABELS}
        for org in orgs: counts[effective_status(org)]+=1
        metrics=[('إجمالي المؤسسات',len(orgs),'wallet'),('الاشتراكات النشطة',counts['active'],'cash'),('في انتظار التفعيل',counts['pending'],'deposit'),('الاشتراكات المنتهية',counts['expired'],'deposit'),('المؤسسات الموقوفة',counts['suspended'],'deposit')]
        b='<div class="metrics platform-metrics">'+''.join(f'<div class="metric {cls}"><span>{label}</span><strong>{n}</strong></div>' for label,n,cls in metrics)+'</div>'
        rows=[]
        for org in orgs:
            state=effective_status(org)
            if q and q.lower() not in ' '.join(str(org[k] or '') for k in ('name','code','owner_name','owner_login')).lower(): continue
            if state_filter and state_filter!=state: continue
            rows.append([enc(org['name']),enc(org['code']),enc(org['owner_name'] or '—'),org['workers'],status_badge(org),enc(org['subscription_until'] or '—'),f'<a class="secondary" href="/platform/org/{org["id"]}">إدارة الاشتراك</a>'])
        filters='<form class="platform-filter" action="/platform" method="get">'+field('البحث',f'<input name="q" value="{enc(q)}" placeholder="اسم المؤسسة أو رمزها">')+field('الحالة',filter_select('state',list(STATUS_LABELS.items()),state_filter))+button('بحث')+'</form>'
        b+=card('المؤسسات',filters+table(['المؤسسة','الرمز','المسؤول','العمال','الحالة','صالحة حتى UTC','الإجراء'],rows),'لا تعرض هذه اللوحة أرصدة المؤسسات أو معاملاتها أو ودائع زبائنها.')
    return page(u,'إدارة الاشتراكات',b,req.query_params.get('msg',''))

def subscription_table(rows):
    return table(['التاريخ UTC','المؤسسة','الإجراء','الحالة السابقة','الصلاحية الجديدة','المبلغ المسجل MRU','مرجع الدفع','السبب','المدير'],[[enc(r['created']),enc(r['org_name']),('تفعيل / تجديد' if r['action']=='activate' else 'إيقاف'),STATUS_LABELS.get(r['old_status'],'—'),enc(r['new_until'] or '—'),money(r['amount']),enc(r['payment_reference'] or '—'),enc(r['reason']),enc(r['admin_name'])] for r in rows])

def subscription_rows(c,org_id=None):
    sql='SELECT h.*,o.name org_name,a.name admin_name FROM subscription_history h JOIN organizations o ON o.id=h.org_id JOIN platform_admins a ON a.id=h.admin_id'
    args=()
    if org_id is not None: sql+=' WHERE h.org_id=?'; args=(org_id,)
    return c.execute(sql+' ORDER BY h.id DESC LIMIT 500',args).fetchall()

@app.get('/platform/history')
def platform_history(req:Request):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    with connect() as c:
        rows=subscription_rows(c)
        b=card('سجل التفعيل والإيقاف',subscription_table(rows),'آخر 500 إجراء. مبالغ الاشتراك مسجلة يدوياً وليست تحصيلات مؤكدة من بوابة دفع.')
    return page(u,'سجل الاشتراكات',b)

@app.get('/platform/org/{org_id}')
def platform_org(req:Request,org_id:int):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    with connect() as c:
        o=c.execute('SELECT * FROM organizations WHERE id=?',(org_id,)).fetchone()
        if not o: return platform_error(u,'المؤسسة غير موجودة.',404)
        info=table(['البيان','القيمة'],[['الرمز',enc(o['code'])],['الحالة',status_badge(o)],['الاشتراك صالح حتى',enc(o['subscription_until'] or 'غير محدد')],['تاريخ التسجيل',enc(o['created'])],['سبب الإيقاف',enc(o['suspension_reason'] or '—')]])
        b=card(enc(o['name']),info)
        end=(dt.datetime.now(dt.timezone.utc).date()+dt.timedelta(days=30)).isoformat()
        if o['subscription_until'] and o['subscription_until']>=today(): end=max(end,o['subscription_until'])
        activation='<input type="hidden" name="action" value="activate">'+field('الاشتراك صالح حتى (شامل اليوم المحدد)',f'<input type="date" name="until" min="{today()}" value="{enc(end)}" required>')+field('المبلغ المقبوض MRU (اختياري)','<input type="number" name="amount" min="0" step="0.01" value="0">')+field('مرجع الدفع (اختياري)',input_('payment_reference','رقم التحويل أو الوصل',required=False))+field('السبب أو ملاحظة الاشتراك',input_('reason','دفع اشتراك / فترة تجريبية'))
        stop='<input type="hidden" name="action" value="suspend">'+field('سبب الإيقاف',input_('reason','عدم دفع الاشتراك مثلاً'))
        b+='<div class="two">'+card('تفعيل أو تجديد',form(u,f'/platform/org/{org_id}',activation,'تفعيل الاشتراك'),'يُفتح الحساب لمسؤول المؤسسة وجميع عمالها النشطين. يتوقف الدخول تلقائياً بعد تاريخ الانتهاء.')+card('إيقاف المؤسسة',form(u,f'/platform/org/{org_id}',stop,'إيقاف المؤسسة'),'يُنهى وصول جميع حسابات المؤسسة فوراً دون حذف أي بيانات.')+'</div>'
        b+=card('سجل هذه المؤسسة',subscription_table(subscription_rows(c,org_id)))
    return page(u,'إدارة اشتراك المؤسسة',b)

@app.post('/platform/org/{org_id}')
async def platform_org_post(req:Request,org_id:int):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    f=await req.form()
    try:
        checked(u,f); action=val(f,'action'); reason=val(f,'reason',250); request_id=val(f,'request_id',100)
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}',request_id): raise ValueError('معرف الطلب غير صالح.')
        if action not in ('activate','suspend'): raise ValueError('إجراء غير صالح.')
        with transaction() as c:
            platform_authorized(c,u)
            o=c.execute('SELECT * FROM organizations WHERE id=?',(org_id,)).fetchone()
            if not o: raise ValueError('المؤسسة غير موجودة.')
            prior=c.execute('SELECT org_id,admin_id FROM subscription_history WHERE request_id=?',(request_id,)).fetchone()
            if prior:
                if prior['org_id']!=org_id or prior['admin_id']!=u['id']: raise ValueError('طلب غير صالح.')
                return redirect(f'/platform/org/{org_id}')
            old_status=effective_status(o)
            if action=='activate':
                until=dt.date.fromisoformat(val(f,'until',10)).isoformat()
                if until<today(): raise ValueError('تاريخ الصلاحية لا يمكن أن يكون في الماضي.')
                amount=cents(f.get('amount') or '0',True); payment_ref=val(f,'payment_reference',120,False)
                c.execute("UPDATE organizations SET status='active',subscription_until=?,suspension_reason='' WHERE id=?",(until,org_id))
            else:
                until=o['subscription_until']; amount=0; payment_ref=''
                c.execute("UPDATE organizations SET status='suspended',suspension_reason=? WHERE id=?",(reason,org_id))
            # Revoke all tenant sessions for this org. A renewal also requires fresh login.
            c.execute('DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE org_id=?)',(org_id,))
            c.execute('INSERT INTO subscription_history(org_id,admin_id,action,old_status,old_until,new_until,amount,payment_reference,reason,created,request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(org_id,u['id'],action,old_status,o['subscription_until'],until,amount,payment_ref,reason,now(),request_id))
        return redirect(f'/platform/org/{org_id}')
    except (ValueError,TypeError,sqlite3.IntegrityError) as e: return platform_error(u,str(e) if isinstance(e,ValueError) else 'تعذر تحديث الاشتراك.')

@app.get('/platform/account')
def platform_account(req:Request):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    b=card('حساب مدير المنصة',table(['البيان','القيمة'],[['الاسم',enc(u['name'])],['المستخدم',enc(u['username'])]]))+card('تغيير كلمة المرور',form(u,'/platform/account',field('كلمة المرور الحالية',input_('current_password',type_='password'))+field('كلمة المرور الجديدة (12 حرفاً على الأقل)',input_('password',type_='password'))+field('تأكيد كلمة المرور',input_('confirm',type_='password')),'حفظ وتسجيل الخروج'))
    return page(u,'حسابي',b)

@app.post('/platform/account')
async def platform_account_post(req:Request):
    u=platform_current(req)
    if not u: return redirect('/platform/login')
    f=await req.form()
    try:
        checked(u,f); pw=val(f,'password',256)
        if len(pw)<12 or pw!=str(f.get('confirm','')): raise ValueError('كلمتا المرور غير متطابقتين أو أقل من 12 حرفاً.')
        if not verify(str(f.get('current_password',''))[:1024],u['password']): raise ValueError('كلمة المرور الحالية غير صحيحة.')
        with transaction() as c:
            platform_authorized(c,u)
            c.execute('UPDATE platform_admins SET password=? WHERE id=?',(password_hash(pw),u['id'])); c.execute('DELETE FROM platform_sessions WHERE admin_id=?',(u['id'],))
        r=redirect('/platform/login'); r.delete_cookie('cp_platform_session',path='/platform'); return r
    except ValueError as e: return platform_error(u,str(e))


initdb()

if __name__=='__main__':
    import argparse, getpass, uvicorn
    ap=argparse.ArgumentParser(); ap.add_argument('command',choices=['serve','backup','platform-admin','platform-reset']); ap.add_argument('--host',default='127.0.0.1'); ap.add_argument('--port',default=8000,type=int); ap.add_argument('--output',default=''); args=ap.parse_args()
    if args.command in ('platform-admin','platform-reset'):
        username=input('Platform administrator username: ').strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{3,60}',username): sys.exit('Invalid username.')
        name=input('Platform administrator display name: ').strip() or 'مدير المنصة' if args.command=='platform-admin' else ''
        p=getpass.getpass('Password (minimum 12 characters): '); p2=getpass.getpass('Confirm password: ')
        if not 12<=len(p)<=256 or p!=p2: sys.exit('Passwords do not match or invalid length.')
        with transaction() as c:
            if args.command=='platform-admin':
                if c.execute('SELECT 1 FROM platform_admins').fetchone(): sys.exit('Platform administrator already exists. Use platform-reset to recover it.')
                c.execute('INSERT INTO platform_admins(username,name,password) VALUES(?,?,?)',(username,name,password_hash(p)))
            else:
                r=c.execute('SELECT id FROM platform_admins WHERE LOWER(username)=LOWER(?)',(username,)).fetchone()
                if not r: sys.exit('Platform administrator not found.')
                c.execute('UPDATE platform_admins SET password=? WHERE id=?',(password_hash(p),r['id'])); c.execute('DELETE FROM platform_sessions WHERE admin_id=?',(r['id'],))
        print('Platform administrator saved successfully.')
    elif args.command=='backup':
        if DATABASE_URL: sys.exit('For PostgreSQL use a secured pg_dump backup; SQLite backup is not available.')
        if not args.output: sys.exit('Specify --output backup.sqlite3')
        target=Path(args.output).resolve()
        if target.exists(): sys.exit('Output already exists; choose a new path.')
        target.parent.mkdir(parents=True,exist_ok=True)
        with connect() as source, sqlite3.connect(target) as dest: source.backup(dest)
        print('Backup saved:',target)
    else: uvicorn.run(app,host=args.host,port=args.port)
