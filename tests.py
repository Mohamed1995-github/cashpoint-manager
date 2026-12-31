"""Integration tests; use a throwaway database, never the actual ledger."""
import datetime as dt, os, re, secrets, sqlite3, tempfile, unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from fastapi.testclient import TestClient

TMP=tempfile.TemporaryDirectory()
os.environ['CASHPOINT_DB']=str(Path(TMP.name)/'test.sqlite3')
# Never let tests touch the application's actual database. A PostgreSQL test URL
# must point to a disposable, empty local server explicitly named cashpoint_test.
os.environ.pop('CASHPOINT_DATABASE_URL',None)
test_url=os.getenv('CASHPOINT_TEST_POSTGRES_URL','')
if test_url:
    parsed=urlsplit(test_url)
    if parsed.hostname not in ('127.0.0.1','localhost') or parsed.username!='cashpoint_test':
        raise RuntimeError('PostgreSQL test database must be a disposable localhost instance, user cashpoint_test.')
    os.environ['CASHPOINT_DATABASE_URL']=test_url
os.environ['CASHPOINT_SECURE_COOKIE']='0'
os.environ['CASHPOINT_ALLOW_SIGNUP']='1'
import app

PW='Test-only-password-2026!'

def hidden(r,k):
    m=re.search(r'name="'+k+r'" value="([^"]+)"',r.text)
    if not m: raise AssertionError(f'Missing form token {k}: {r.status_code} {r.text[:300]}')
    return m.group(1)

def signup(code,name):
    cli=TestClient(app.app,follow_redirects=False)
    token=hidden(cli.get('/signup'),'signup_csrf')
    r=cli.post('/signup',data={'signup_csrf':token,'org_code':code,'org_name':name,'name':'Owner '+code,'username':'admin','password':PW,'confirm':PW})
    assert r.status_code==200, r.text
    return cli

def login(cli,code,user,expected=303,password=PW):
    token=hidden(cli.get('/login'),'login_csrf')
    r=cli.post('/login',data={'login_csrf':token,'org_code':code,'username':user,'password':password})
    assert r.status_code==expected,r.text
    return r

def send(cli,path,data,formpath=None,req_id=None):
    page=cli.get(formpath or path)
    token=hidden(page,'csrf')
    return cli.post(path,data={'csrf':token,'request_id':req_id or secrets.token_urlsafe(24),**data})

def wallet_ids(code):
    with app.connect() as c: return [r[0] for r in c.execute('SELECT w.id FROM wallets w JOIN organizations o ON o.id=w.org_id WHERE o.code=? ORDER BY w.id',(code,))]

def rid(response):
    assert response.status_code==303,response.text
    return int(response.headers['location'].split('/')[-1])

class IntegrationTests(unittest.TestCase):
    def test_tenancy_and_ledger(self):
        public=TestClient(app.app,follow_redirects=False)
        self.assertNotIn('/platform/login',public.get('/login').text)
        self.assertNotIn('دخول مدير المنصة',public.get('/login').text)
        self.assertNotIn('/platform/login',public.get('/signup').text)
        self.assertEqual(public.get('/platform/login').status_code,200)
        self.assertEqual(public.get('/healthz').json(),{'status':'ok'})
        a=signup('alpha','Alpha Institute'); b=signup('beta','Beta Institute')
        # Public registration is pending and cannot be activated by an institution owner.
        self.assertEqual(login(a,'alpha','admin',expected=403).status_code,403)
        self.assertEqual(a.get('/management').status_code,303)
        self.assertEqual(a.get('/platform').headers.get('location'),'/platform/login')
        with app.transaction() as c:
            orgs={r['code']:r['id'] for r in c.execute('SELECT * FROM organizations')}
            self.assertEqual(c.execute('SELECT status FROM organizations WHERE id=?',(orgs['alpha'],)).fetchone()[0],'pending')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM points WHERE org_id=?',(orgs['alpha'],)).fetchone()[0],1)
            for oid in orgs.values():
                self.assertEqual({r[0] for r in c.execute('SELECT name FROM wallets WHERE org_id=?',(oid,))},set(app.DEFAULT_WALLETS))
            # Simulate an existing tenant with a custom spelling and a missing wallet.
            c.execute("UPDATE wallets SET name='click' WHERE org_id=? AND name='Click'",(orgs['alpha'],))
            c.execute("DELETE FROM wallets WHERE org_id=? AND name='BIM'",(orgs['alpha'],))
            click_id=c.execute("SELECT id FROM wallets WHERE org_id=? AND name='click'",(orgs['alpha'],)).fetchone()[0]
            c.execute('INSERT INTO platform_admins(username,name,password) VALUES(?,?,?)',('superadmin','Platform Admin',app.password_hash(PW)))
        app.initdb(); app.initdb()
        with app.connect() as c:
            names={r[0] for r in c.execute('SELECT name FROM wallets WHERE org_id=?',(orgs['alpha'],))}
            self.assertEqual(names,(set(app.DEFAULT_WALLETS)-{'Click'})|{'click'})
            self.assertEqual(c.execute("SELECT id FROM wallets WHERE org_id=? AND name='click'",(orgs['alpha'],)).fetchone()[0],click_id)
        admin=TestClient(app.app,follow_redirects=False)
        token=hidden(admin.get('/platform/login'),'platform_csrf')
        self.assertEqual(admin.post('/platform/login',data={'platform_csrf':token,'username':'admin','password':PW}).status_code,401)
        token=hidden(admin.get('/platform/login'),'platform_csrf')
        self.assertEqual(admin.post('/platform/login',data={'platform_csrf':token,'username':'superadmin','password':PW}).status_code,303)
        self.assertEqual(admin.get('/platform').status_code,200)
        self.assertEqual(admin.get('/ledger').headers.get('location'),'/login')
        self.assertEqual(admin.get('/management').headers.get('location'),'/login')
        until=(dt.datetime.now(dt.timezone.utc).date()+dt.timedelta(days=30)).isoformat()
        for oid in orgs.values():
            self.assertEqual(send(admin,f'/platform/org/{oid}',{'action':'activate','until':until,'amount':'500','payment_reference':'SUB-1','reason':'subscription paid'}).status_code,303)
        login(a,'ALPHA','ADMIN'); login(b,'beta','admin')
        self.assertEqual(a.get('/platform').headers.get('location'),'/platform/login')
        self.assertEqual(a.post(f"/platform/org/{orgs['alpha']}",data={'action':'suspend','reason':'forged'}).headers.get('location'),'/platform/login')
        # Transaction recording is hidden until the institution turns it on.
        for client in (a,b):
            self.assertNotIn('href="/entry"',client.get('/').text)
            for path in ('/entry','/daily','/funding'): self.assertEqual(client.get(path).status_code,400,path)
            self.assertEqual(send(client,'/entry',{'kind':'cashin','amount':'1'},'/management').status_code,400)
            self.assertEqual(send(client,'/management',{'action':'transactions','enabled':'1'}).status_code,303)
            self.assertIn('href="/entry"',client.get('/').text)
        for client,point in [(a,'Alpha Branch'),(b,'Beta Branch')]:
            self.assertEqual(send(client,'/management',{'action':'point','name':point,'wallet':wallet_ids('alpha' if client is a else 'beta')}).status_code,303)
        with app.connect() as c:
            orgs={r['code']:r['id'] for r in c.execute('SELECT * FROM organizations')}
            ap=c.execute('SELECT id FROM points WHERE org_id=? AND name=?',(orgs['alpha'],'Alpha Branch')).fetchone()[0]
            bp=c.execute('SELECT id FROM points WHERE org_id=? AND name=?',(orgs['beta'],'Beta Branch')).fetchone()[0]
            aw=c.execute("SELECT id FROM wallets WHERE org_id=? AND name='Bankily'",(orgs['alpha'],)).fetchone()[0]
            bw=c.execute("SELECT id FROM wallets WHERE org_id=? AND name='Bankily'",(orgs['beta'],)).fetchone()[0]
        # Both owners can use identical worker login names without sharing credentials/tenants.
        for client,p,name,user in [(a,ap,'Alpha Worker 1','worker'),(a,ap,'Alpha Worker 2','worker2'),(b,bp,'Beta Worker 1','worker')]:
            self.assertEqual(send(client,'/management',{'action':'worker','point_id':p,'name':name,'username':user,'password':PW}).status_code,303)
        self.assertEqual(send(a,'/management',{'action':'worker','point_id':ap,'name':'Duplicate','username':'WORKER','password':PW}).status_code,400)
        for client,p,w in [(a,ap,aw),(b,bp,bw)]:
            rid(send(client,'/funding',{'point_id':p,'kind':'cash_add','amount':'1000','note':'opening cash'}))
            rid(send(client,'/funding',{'point_id':p,'kind':'wallet_add','wallet_id':w,'amount':'800','note':'opening wallet'}))
        w1=TestClient(app.app,follow_redirects=False); login(w1,'alpha','worker')
        w2=TestClient(app.app,follow_redirects=False); login(w2,'alpha','worker2')
        wb=TestClient(app.app,follow_redirects=False); login(wb,'beta','worker')
        # Repeat submit is idempotent. Worker cannot switch branches by forging the point ID.
        nonce=secrets.token_urlsafe(24)
        payload={'point_id':bp,'wallet_id':aw,'kind':'cashin','amount':'100','fee':'5','reference':'ALPHA-PRIVATE-REF'}
        ar=rid(send(w1,'/entry',payload,req_id=nonce)); self.assertEqual(rid(send(w1,'/entry',payload,req_id=nonce)),ar)
        br=rid(send(wb,'/entry',{'wallet_id':bw,'kind':'cashout','amount':'50','fee':'2','reference':'BETA-PRIVATE-REF'}))
        ar2=rid(send(w2,'/entry',{'wallet_id':aw,'kind':'cashout','amount':'10','fee':'1','reference':'ALPHA-WORKER2'}))
        deposit=rid(send(w1,'/deposits',{'name':'Alpha Depositor','phone':'12345678','amount':'300','note':'private deposit'}))
        bdeposit=rid(send(wb,'/deposits',{'name':'Beta Depositor','phone':'87654321','amount':'100'}))
        # Tenant and worker isolation: pages and direct object IDs.
        for path in ['/','/management','/ledger','/deposits','/funding','/export']:
            r=a.get(path); self.assertEqual(r.status_code,200,path)
            self.assertNotIn('Beta Branch',r.text,path); self.assertNotIn('Beta Depositor',r.text,path); self.assertNotIn('BETA-PRIVATE-REF',r.text,path)
        self.assertIn('Alpha Depositor',a.get('/deposits').text)
        for cli,other in [(a,br),(b,ar),(w1,ar2),(w1,br),(w2,deposit),(wb,bdeposit+1)]:
            self.assertEqual(cli.get(f'/receipt/{other}').status_code,403)
        self.assertEqual(w1.get(f'/receipt/{ar}').status_code,200)
        self.assertIn('Alpha Depositor',w1.get('/my-work').text)
        self.assertNotIn(str(ar2)+'</a>',w1.get('/my-work').text)
        for path in ['/management','/funding','/ledger','/export',f'/reverse/{ar}']:
            self.assertEqual(w1.get(path).status_code,403,path)
        self.assertEqual(send(w1,'/entry',{'wallet_id':bw,'kind':'cashin','amount':'1','fee':'0'}).status_code,400)
        self.assertEqual(send(a,'/funding',{'point_id':bp,'kind':'cash_add','amount':'1','note':'forged'}).status_code,400)
        self.assertEqual(send(w1,'/refund',{'person_id':1,'amount':'1','note':'forged'},'/deposits').status_code,403)
        self.assertEqual(a.get(f'/reverse/{br}').status_code,400)
        with app.connect() as c:
            aperson=c.execute('SELECT id FROM people WHERE org_id=?',(orgs['alpha'],)).fetchone()[0]
            bperson=c.execute('SELECT id FROM people WHERE org_id=?',(orgs['beta'],)).fetchone()[0]
            buid=c.execute("SELECT id FROM users WHERE org_id=? AND role='worker'",(orgs['beta'],)).fetchone()[0]
            self.assertEqual(c.execute('SELECT point_id FROM ledger WHERE id=?',(ar,)).fetchone()[0],ap)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM ledger WHERE request_id=?',(nonce,)).fetchone()[0],1)
            with self.assertRaises(sqlite3.IntegrityError): c.execute('INSERT INTO people(org_id,point_id,name) VALUES(?,?,?)',(orgs['alpha'],bp,'forged'))
        self.assertEqual(a.get(f'/person/{bperson}').status_code,400)
        self.assertEqual(send(a,'/refund',{'person_id':bperson,'amount':'1','note':'forged'},'/deposits').status_code,400)
        self.assertEqual(send(a,'/management',{'action':'toggle','user_id':buid}).status_code,400)
        # Prior to refund: cash 1396, float 710, liability 300, fee 6.
        with app.connect() as c:
            bal=c.execute('SELECT SUM(cash),SUM(float),SUM(liability),SUM(revenue) FROM ledger WHERE org_id=?',(orgs['alpha'],)).fetchone()
            self.assertEqual(tuple(bal),(139600,71000,30000,600))
            total,points,wallets,details=app.financial_report(c,orgs['alpha'],app.today())
            self.assertEqual(total['float']+total['liability'],101000)
            self.assertEqual([total[k] for k in ('day_in','day_out','day_rev','day_deposit','day_refund')],[10000,1000,600,30000,0])
            self.assertEqual([wallets[aw][k] for k in ('float','day_in','day_out','day_rev')],[71000,10000,1000,600])
            self.assertEqual(details[ap,aw]['day_rev'],600)
            # The deposit is held by the institution, not in the point's cash box.
            self.assertEqual((points[ap]['liability'],points[ap]['cash'],total['cash']),(0,109600,139600))
            self.assertEqual(len(wallets),6)
            self.assertTrue(all(r['float']==0 and r['day_rev']==0 for wid,r in wallets.items() if wid!=aw))
            bt,_,bw_report,_=app.financial_report(c,orgs['beta'],app.today())
            self.assertEqual((bt['day_deposit'],bw_report[bw]['day_out'],bw_report[bw]['day_rev']),(10000,5000,200))
        self.assertIn('رأس مال المؤسسة',a.get('/').text)
        self.assertIn('710.00',a.get('/').text)
        self.assertIn('الحركة اليومية للمحافظ',a.get('/').text)
        self.assertIn('Gaza pay',a.get('/').text)
        self.assertIn('حساب ودائع المؤسسة',a.get('/deposits').text)
        self.assertNotIn('حساب ودائع المؤسسة',w1.get('/deposits').text)
        self.assertNotIn('صرف وديعة لصاحبها',w1.get('/deposits').text)
        self.assertNotIn('إضافة نوع محفظة',a.get('/management').text)
        self.assertEqual(send(a,'/management',{'action':'wallet','name':'Extra'}).status_code,400)
        with app.connect() as c:
            click=c.execute("SELECT id FROM wallets WHERE org_id=? AND name='Click'",(orgs['beta'],)).fetchone()[0]
        rid(send(b,'/funding',{'point_id':bp,'kind':'wallet_add','wallet_id':click,'amount':'250','note':'Click opening'}))
        rid(send(wb,'/entry',{'wallet_id':click,'kind':'cashout','amount':'20','fee':'1'}))
        rid(send(wb,'/entry',{'wallet_id':click,'kind':'cashin','amount':'30','fee':'2'}))
        with app.connect() as c:
            bt,_,w_report,_=app.financial_report(c,orgs['beta'],app.today())
            self.assertEqual([w_report[click][k] for k in ('float','day_out','day_in','day_rev')],[24000,2000,3000,300])
            self.assertEqual([w_report[bw][k] for k in ('float','day_out','day_in','day_rev')],[85000,5000,0,200])
            self.assertEqual([bt[k] for k in ('float','day_out','day_in','day_rev')],[109000,7000,3000,500])
        # Earmarked cash cannot be removed even if total cash is sufficient.
        self.assertEqual(send(a,'/funding',{'point_id':ap,'kind':'cash_remove','amount':'1200','note':'reserved'}).status_code,400)
        self.assertEqual(send(a,'/refund',{'person_id':aperson,'amount':'301','note':'excess'},'/deposits').status_code,400)
        rid(send(a,'/refund',{'person_id':aperson,'amount':'100','note':'return cash'},'/deposits'))
        rid(send(a,f'/reverse/{ar2}',{'note':'correction'}))
        self.assertEqual(a.get(f'/reverse/{ar2}').status_code,400)
        with app.connect() as c:
            bal=c.execute('SELECT SUM(cash),SUM(float),SUM(liability),SUM(revenue) FROM ledger WHERE org_id=?',(orgs['alpha'],)).fetchone()
            self.assertEqual(tuple(bal),(130500,70000,20000,500))
            total,_,wallets,_=app.financial_report(c,orgs['alpha'],app.today())
            self.assertEqual(total['float']+total['liability'],90000)
            self.assertEqual([total[k] for k in ('day_deposit','day_refund','deposited','refunded','liability')],[30000,10000,30000,10000,20000])
            self.assertEqual([wallets[aw][k] for k in ('float','day_in','day_out','day_rev')],[70000,10000,0,500])
        # A correction of a previous day's transaction is signed today, not
        # silently removed from the old day's report (current balance unchanged).
        previous=(dt.date.fromisoformat(app.today())-dt.timedelta(days=1)).isoformat()
        with app.transaction() as c:
            old_created=c.execute('SELECT created FROM ledger WHERE id=?',(ar2,)).fetchone()[0]
            c.execute('UPDATE ledger SET created=? WHERE id=?',(previous+' 12:00:00',ar2))
        with app.connect() as c:
            _,_,today_wallets,_=app.financial_report(c,orgs['alpha'],app.today())
            _,_,previous_wallets,_=app.financial_report(c,orgs['alpha'],previous)
            self.assertEqual([today_wallets[aw][k] for k in ('float','day_out','day_rev')],[70000,-1000,400])
            self.assertEqual([previous_wallets[aw][k] for k in ('day_in','day_out','day_rev')],[0,1000,100])
        with app.transaction() as c:
            c.execute('UPDATE ledger SET created=? WHERE id=?',(old_created,ar2))
        self.assertIn('ALPHA-PRIVATE-REF',a.get('/export').text)
        self.assertNotIn('BETA-PRIVATE-REF',a.get('/export').text)
        self.assertEqual(w1.post('/entry',data={'wallet_id':aw,'amount':'10','kind':'cashin','fee':'0'}).status_code,400)
        self.assertEqual(w1.get('/static/style.css').status_code,200)
        self.assertEqual(w1.get('/account').status_code,200)
        self.assertEqual(send(w1,'/account',{'current_password':PW,'password':'Replacement-password-2026!','confirm':'Replacement-password-2026!'}).status_code,303)
        self.assertEqual(w1.get('/my-work').status_code,303)
        login_token=hidden(w1.get('/login'),'login_csrf')
        self.assertEqual(w1.post('/login',data={'login_csrf':login_token,'org_code':'alpha','username':'worker','password':'Replacement-password-2026!'}).status_code,303)
        self.assertEqual(w1.get('/my-work').status_code,200)
        # Platform admin may manage subscriptions but not see tenant transactions or personal deposits.
        screen=admin.get('/platform').text
        self.assertIn('Alpha Institute',screen); self.assertIn('Beta Institute',screen)
        self.assertNotIn('Alpha Depositor',screen); self.assertNotIn('ALPHA-PRIVATE-REF',admin.get('/platform/history').text)
        self.assertEqual(admin.get(f'/receipt/{ar}').headers.get('location'),'/login')
        oid=orgs['alpha']; admin_path=f'/platform/org/{oid}'
        stale_csrf=hidden(w1.get('/entry'),'csrf')
        stale_owner_csrf=hidden(a.get('/management'),'csrf')
        self.assertEqual(admin.post(admin_path,data={'action':'suspend','reason':'missing csrf'}).status_code,400)
        self.assertEqual(send(admin,admin_path,{'action':'suspend','reason':'Unpaid'}).status_code,303)
        # Existing tenant sessions revoked, including browser forms already opened before suspension.
        for cli,path in [(a,'/'),(a,'/export'),(w1,'/my-work'),(w2,f'/receipt/{ar2}')]:
            self.assertEqual(cli.get(path).headers.get('location'),'/login')
        self.assertEqual(w1.post('/entry',data={'csrf':stale_csrf,'request_id':secrets.token_urlsafe(24),'wallet_id':aw,'kind':'cashin','amount':'1','fee':'0'}).headers.get('location'),'/login')
        self.assertEqual(a.post('/management',data={'csrf':stale_owner_csrf,'action':'point','name':'forged'}).headers.get('location'),'/login')
        self.assertEqual(login(a,'alpha','admin',expected=403).status_code,403)
        self.assertEqual(login(w1,'alpha','worker',expected=403,password='Replacement-password-2026!').status_code,403)
        self.assertEqual(b.get('/').status_code,200); self.assertEqual(wb.get('/my-work').status_code,200)
        self.assertIn('Unpaid',admin.get(admin_path).text)
        # Renewal restores access, not old sessions; no financial data or ledger balances are changed.
        nonce2=secrets.token_urlsafe(24)
        renewal={'action':'activate','until':until,'amount':'500','payment_reference':'SUB-2','reason':'Paid'}
        self.assertEqual(send(admin,admin_path,renewal,req_id=nonce2).status_code,303)
        self.assertEqual(send(admin,admin_path,renewal,req_id=nonce2).status_code,303)
        self.assertEqual(a.get('/').headers.get('location'),'/login')
        login(a,'alpha','admin'); login(w1,'alpha','worker',password='Replacement-password-2026!')
        self.assertEqual(w1.get(f'/receipt/{ar}').status_code,200)
        with app.connect() as c:
            self.assertEqual(tuple(c.execute('SELECT SUM(cash),SUM(float),SUM(liability),SUM(revenue) FROM ledger WHERE org_id=?',(oid,)).fetchone()),(130500,70000,20000,500))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM subscription_history WHERE request_id=?',(nonce2,)).fetchone()[0],1)
        # Automatic expiry uses UTC and blocks even an existing authenticated session.
        past=(dt.datetime.now(dt.timezone.utc).date()-dt.timedelta(days=1)).isoformat()
        with app.transaction() as c: c.execute('UPDATE organizations SET subscription_until=? WHERE id=?',(past,oid))
        self.assertEqual(w1.get('/entry').headers.get('location'),'/login')
        self.assertEqual(login(a,'alpha','admin',expected=403).status_code,403)
        self.assertIn('منتهية الاشتراك',admin.get(admin_path).text)
        self.assertEqual(send(admin,admin_path,{'action':'activate','until':past,'amount':'0','reason':'invalid expired date'}).status_code,400)
        self.assertEqual(send(admin,admin_path,renewal).status_code,303); login(a,'alpha','admin')
        self.assertEqual(a.get('/').status_code,200)
        # Two simultaneous withdrawals cannot both spend the same available cash.
        login(w1,'alpha','worker',password='Replacement-password-2026!'); login(w2,'alpha','worker2')
        def withdraw(client):
            return send(client,'/entry',{'wallet_id':aw,'kind':'cashout','amount':'1000','fee':'0'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(withdraw,[w1,w2])),[303,400])
        with app.connect() as c:
            self.assertEqual(tuple(c.execute('SELECT SUM(cash),SUM(float),SUM(liability),SUM(revenue) FROM ledger WHERE org_id=?',(oid,)).fetchone()),(30500,170000,20000,500))

        # Daily batches: a new branch with opening balances and manual totals.
        self.assertEqual(send(a,'/management',{'action':'point','name':'Daily Branch','wallet':wallet_ids('alpha')}).status_code,303)
        with app.connect() as c:
            pp=c.execute("SELECT id FROM points WHERE org_id=? AND name='Daily Branch'",(oid,)).fetchone()[0]
            ws={r['name']:r['id'] for r in c.execute('SELECT id,name FROM wallets WHERE org_id=?',(oid,))}
        bim,sed,gaza,click=(ws[k] for k in ('BIM','Sedad','Gaza pay','click'))
        rid(send(a,'/funding',{'point_id':pp,'kind':'cash_add','amount':'1000','note':'opening cash'}))
        self.assertEqual(send(a,'/management',{'action':'worker','point_id':pp,'name':'Daily Worker','username':'dailyworker','password':PW}).status_code,303)
        dw=TestClient(app.app,follow_redirects=False); login(dw,'alpha','dailyworker')
        self.assertIn('الرصيد الافتتاحي لأول مرة',a.get(f'/daily?point_id={pp}').text)
        self.assertNotIn('name="opening_',dw.get('/daily').text)
        self.assertNotIn('النقد المتاح لهذه النقطة',dw.get('/daily').text)
        self.assertNotIn('Alpha Branch',dw.get('/daily').text)
        common={'point_id':pp,'day':app.today()}
        payload={**common,f'opening_{bim}':'500',f'out_{bim}':'100',f'in_{bim}':'40',f'fee_{bim}':'5',
                 f'opening_{sed}':'300',f'out_{sed}':'20',f'in_{sed}':'80',f'fee_{sed}':'3','note':'Owner daily totals'}
        nonce3=secrets.token_urlsafe(24)
        owner_batch=rid(send(a,'/daily',payload,req_id=nonce3))
        self.assertEqual(rid(send(a,'/daily',payload,req_id=nonce3)),owner_batch)
        self.assertEqual(send(a,'/daily',payload).status_code,400)
        self.assertEqual(send(a,'/daily',{**common,f'opening_{bim}':'50'}).status_code,400)
        self.assertEqual(a.get(f'/daily/receipt/{owner_batch}').status_code,200)
        self.assertEqual(dw.get(f'/daily/receipt/{owner_batch}').status_code,403)
        self.assertEqual(b.get(f'/daily/receipt/{owner_batch}').status_code,403)
        self.assertEqual(send(dw,'/daily',{**common,f'opening_{gaza}':'50'}).status_code,400)
        self.assertEqual(send(dw,'/daily',{**common,'point_id':bp,f'out_{bim}':'1'}).status_code,400)
        self.assertEqual(send(dw,'/daily',{**common,f'out_{bw}':'1'}).status_code,400)
        self.assertEqual(send(dw,'/daily',{**common,'day':'2020-01-01',f'out_{bim}':'1'}).status_code,400)
        self.assertEqual(send(a,'/daily',{**common,f'opening_{gaza}':'100',f'out_{click}':'5000'}).status_code,400)
        with app.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM daily_batches WHERE org_id=?',(oid,)).fetchone()[0],1)
            state,cash,owed=app.wallet_state(c,oid,pp)
            self.assertEqual((state[bim],state[sed],cash,owed),(56000,24000,100800,0))
            self.assertNotIn(gaza,state); self.assertNotIn(click,state)
        # Another employee may aggregate only their own activity.
        worker_payload={**common,f'out_{bim}':'30',f'in_{bim}':'20',f'fee_{bim}':'1',f'out_{sed}':'10',f'in_{sed}':'20',f'fee_{sed}':'2'}
        worker_batch=rid(send(dw,'/daily',worker_payload))
        self.assertEqual(dw.get(f'/daily/receipt/{worker_batch}').status_code,200)
        self.assertEqual(w1.get(f'/daily/receipt/{worker_batch}').status_code,403)
        self.assertEqual(send(dw,'/daily',worker_payload).status_code,400)
        self.assertEqual(send(dw,'/entry',{'wallet_id':bim,'kind':'cashin','amount':'1','fee':'0'}).status_code,400)
        self.assertEqual(send(dw,'/daily',{**common,f'in_{gaza}':'1'}).status_code,400)
        with app.connect() as c:
            _,pts,_,details=app.financial_report(c,oid,app.today())
            self.assertEqual([pts[pp][k] for k in ('cash','float','day_in','day_out','day_rev')],[101100,80000,16000,16000,1100])
            self.assertEqual([details[pp,bim][k] for k in ('float','day_in','day_out','day_rev')],[57000,6000,13000,600])
            self.assertEqual([details[pp,sed][k] for k in ('float','day_in','day_out','day_rev')],[23000,10000,3000,500])
            worker_item=c.execute("SELECT l.id FROM ledger l JOIN daily_batch_items i ON i.org_id=l.org_id AND i.ledger_id=l.id WHERE i.batch_id=? AND l.wallet_id=?",(worker_batch,bim)).fetchone()[0]
        self.assertIn('تفاصيل الدفعة اليومية',dw.get(f'/receipt/{worker_item}').text)
        self.assertIn('Daily_withdrawal_MRU',a.get('/export').text)
        self.assertEqual(send(dw,f'/reverse/{worker_item}',{'note':'forged'},'/daily').status_code,403)
        rid(send(a,f'/reverse/{worker_item}',{'note':'Correct worker batch'}))
        with app.connect() as c:
            _,_,_,details=app.financial_report(c,oid,app.today())
            self.assertEqual([details[pp,bim][k] for k in ('float','day_in','day_out','day_rev')],[56000,4000,10000,500])
        self.assertIn('معكوس',dw.get(f'/daily/receipt/{worker_batch}').text)
        # A reversal of an aggregate posted on the prior day contributes its
        # signed totals today, while the original remains in the previous day.
        with app.transaction() as c:
            original_time=c.execute('SELECT created FROM ledger WHERE id=?',(worker_item,)).fetchone()[0]
            c.execute('UPDATE ledger SET created=? WHERE id=?',(previous+' 15:00:00',worker_item))
        with app.connect() as c:
            _,_,_,details=app.financial_report(c,oid,app.today())
            _,_,_,prior_details=app.financial_report(c,oid,previous)
            self.assertEqual([details[pp,bim][k] for k in ('float','day_in','day_out','day_rev')],[56000,2000,7000,400])
            self.assertEqual([prior_details[pp,bim][k] for k in ('day_in','day_out','day_rev')],[2000,3000,100])
        with app.transaction() as c: c.execute('UPDATE ledger SET created=? WHERE id=?',(original_time,worker_item))
        rid(send(dw,'/entry',{'wallet_id':bim,'kind':'cashin','amount':'10','fee':'1'}))
        self.assertEqual(send(dw,'/daily',{**common,f'out_{bim}':'2'}).status_code,400)
        # Two simultaneous submissions, from separate sessions of the same
        # employee with different nonces, cannot both enter today's total.
        dw2=TestClient(app.app,follow_redirects=False); login(dw2,'alpha','dailyworker')
        def daily_once(client):
            return send(client,'/daily',{**common,f'out_{click}':'10',f'fee_{click}':'1'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(daily_once,[dw,dw2])),[303,400])
        with app.connect() as c:
            _,_,_,details=app.financial_report(c,oid,app.today())
            self.assertEqual([details[pp,click][k] for k in ('float','day_out','day_rev')],[1000,1000,100])
        self.assertEqual(send(admin,admin_path,{'action':'suspend','reason':'Test batch lock'}).status_code,303)
        self.assertEqual(dw.get('/daily').headers.get('location'),'/login')

    def test_daily_register_and_points(self):
        a=signup('gamma','Gamma Institute')
        with app.transaction() as c:
            oid=c.execute("SELECT id FROM organizations WHERE code='gamma'").fetchone()[0]
            c.execute("UPDATE organizations SET status='active' WHERE id=?",(oid,))
            main=c.execute('SELECT id FROM points WHERE org_id=?',(oid,)).fetchone()[0]
            ws={r['name']:r['id'] for r in c.execute('SELECT id,name FROM wallets WHERE org_id=?',(oid,))}
            other=c.execute('SELECT id FROM points WHERE org_id<>?',(oid,)).fetchone()
        login(a,'gamma','admin')
        self.assertEqual(a.get('/').status_code,200)
        self.assertEqual(send(a,'/management',{'action':'worker','point_id':main,'name':'Gamma Worker','username':'worker','password':PW}).status_code,303)
        w=TestClient(app.app,follow_redirects=False); login(w,'gamma','worker')
        self.assertEqual(w.get('/').headers['location'],'/register')
        self.assertNotIn('href="/entry"',w.get('/register').text)
        day=app.today(); yday=(dt.date.fromisoformat(day)-dt.timedelta(days=1)).isoformat()
        bank,sed=ws['Bankily'],ws['Sedad']
        base={'point_id':main,'day':day}
        def save(cli,data,**k): return send(cli,'/register',{'version':hidden(cli.get(f"/register?point_id={main}&day={data.get('day',day)}"),'version'),**base,**data},**k)
        # Yesterday's closing (entered by the owner) becomes today's suggested opening.
        self.assertEqual(save(a,{'day':yday,f'open_{bank}':'900',f'close_{bank}':'1000','cash_open':'400','cash_close':'500',f'profit_{bank}':'7'}).status_code,303)
        self.assertEqual(send(w,'/register',{**base,'version':'1','day':yday,'cash_open':'1'}).status_code,400)
        page=w.get('/register').text
        # The opening is an empty field on the first day; afterwards it is shown as
        # the previous closing and cannot be typed, except for a wallet never used.
        head='<th>المحفظة</th><th>رصيد الافتتاح (Ouverture)</th><th>رصيد الإغلاق'
        self.assertIn(head,page); self.assertIn('<div class="fixed">1,000.00</div>',page); self.assertIn('<div class="fixed">500.00</div>',page)
        first=a.get(f'/register?day={yday}').text
        self.assertIn(head,first); self.assertIn(f'name="open_{bank}"',first); self.assertNotIn('<div class="fixed">',first)
        self.assertNotIn(f'name="open_{bank}"',page); self.assertNotIn('name="cash_open"',page); self.assertIn(f'name="open_{sed}"',page)
        # Morning: opening only, by the worker, with a person leaving money.
        nonce=secrets.token_urlsafe(24)
        morning={f'open_{bank}':'1',f'open_{sed}':'200','cash_open':'500'}
        self.assertEqual(save(w,morning,req_id=nonce).status_code,303)
        self.assertEqual(save(w,morning,req_id=nonce).status_code,303)
        rid(send(w,'/deposits',{'name':'Person One','phone':'22','amount':'300'}))
        with app.connect() as c:
            person=c.execute('SELECT id FROM people WHERE org_id=?',(oid,)).fetchone()[0]; box=app.deposit_box_id(c,oid)
            self.assertEqual(app.balances(c,oid,box,None,person),(30000,0,30000)); self.assertEqual(app.balances(c,oid,main)[0],0)
            sheet=c.execute(app.SHEET_SQL+' AND s.day=? GROUP BY s.id,p.id',(oid,day)).fetchone()
            self.assertFalse(app.sheet_closed(sheet)); self.assertEqual(sheet['w_open'],120000)
        self.assertIn('في انتظار الإغلاق',a.get('/').text)
        # Rejected as a whole: worker payout, stale page, foreign wallet, future day, overdrawn person.
        evening={f'open_{bank}':'1000',f'close_{bank}':'900',f'profit_{bank}':'15',f'open_{sed}':'200',f'close_{sed}':'250',f'profit_{sed}':'5','cash_open':'500','cash_close':'570'}
        future=(dt.date.fromisoformat(day)+dt.timedelta(days=1)).isoformat()
        for cli,bad in [(w,{**evening,f'took_{person}':'1'}),(a,{**evening,'version':'0'}),(a,{**evening,'open_999999':'1'}),(a,{**evening,'day':future}),(a,{**evening,'newname_1':'Old page','newleft_1':'5'}),(a,{f'close_{sed}':'5'})]:
            r=send(cli,'/register',{**base,'version':'1',**bad}); self.assertEqual(r.status_code,400,bad)
        self.assertEqual(save(a,evening).status_code,303)
        self.assertEqual(send(a,'/refund',{'person_id':person,'amount':'301','note':'x'},'/deposits').status_code,400)
        rid(send(a,'/refund',{'person_id':person,'amount':'100','note':'x'},'/deposits'))
        with app.connect() as c:
            self.assertEqual(app.balances(c,oid,box,None,person)[2],20000)
            sheet=app.latest_sheets(c,oid)[0]
            self.assertTrue(app.sheet_closed(sheet)); self.assertEqual([sheet[k] for k in ('w_open','w_close','profit','cash_close')],[120000,115000,2000,57000])
            row=app.people_day(c,oid,box,day)[0]
            self.assertEqual([row[k] for k in ('before_day','left_in','taken')],[0,30000,10000])
            self.assertEqual(app.sheet_profit(c,oid,day,day),2000)
        # (1150+570)-(1200+500)=20 = recorded profit; deposits play no part.
        text=a.get('/register').text
        self.assertIn('<strong>الفرق</strong></td><td><strong>0.00</strong>',text); self.assertNotIn('Person One',text)
        self.assertNotIn('مراجعة اليوم',w.get('/register').text)
        # Expenses explain a lower closing cash; the profit itself is untouched.
        spent={**evening,'cash_close':'530','expname_1':'كهرباء','expamount_1':'30','expname_3':'نقل','expamount_3':'10'}
        self.assertEqual(save(w,{**evening,'expname_1':'بلا مبلغ'}).status_code,400)
        self.assertEqual(save(w,spent).status_code,303)
        text=a.get('/register').text
        self.assertIn('<strong>الفرق</strong></td><td><strong>0.00</strong>',text); self.assertIn('كهرباء',text)
        self.assertNotIn('صافي الربح',text); self.assertNotIn('الصافي',a.get('/').text)  # shown, never deducted
        self.assertEqual(save(w,{**spent,'expname_3':'','expamount_3':''}).status_code,303)
        with app.connect() as c: self.assertEqual((app.sheet_expenses(c,oid,day,day),app.latest_sheets(c,oid)[0]['expenses']),(3000,3000))
        # Point capital = wallets 1150 + box 530 = 1680. Institution = 1680 + deposits 200.
        home=a.get('/').text
        for label,value in (('رأس مال المؤسسة','1,880.00'),('مجموع الربح','27.00'),('مجموع التكاليف','30.00'),('مجموع الودائع','200.00')):
            self.assertRegex(home,f'<span>{label}</span><strong>{value} ')
        self.assertIn('<td>1,150.00</td><td>530.00</td><td>1,680.00</td><td>27.00</td><td>30.00</td>',home)
        with app.connect() as c: self.assertEqual(app.point_capital(c,oid,main),(115000,53000))
        # Day details by date: read-only, owner only, one point or all, own tenant.
        found=a.get(f'/days?day={day}').text
        for part in ('كهرباء','Person One','1,680.00','تعديل هذا اليوم'): self.assertIn(part,found)
        # Deposits have their own record at the institution; no point screen shows them.
        for path in (f'/days?day={day}&point={main}',f'/register?point_id={main}',f'/ledger?point={main}'):
            self.assertNotIn('Person One',a.get(path).text,path)
        record=a.get('/deposits').text
        self.assertIn('سجل الودائع',record); self.assertIn('<td>Person One</td><td>300.00</td><td>—</td>',record); self.assertIn('<td>Person One</td><td>—</td><td>100.00</td>',record)
        self.assertNotIn('سجل الودائع',w.get('/deposits').text)
        self.assertIn('رصيد الافتتاح',found); self.assertIn('رصيد الافتتاح',a.get(f'/days?day={yday}&point={main}').text)
        self.assertIn('لا يوجد تسجيل في هذا اليوم',a.get('/days?day=2020-01-01').text)
        self.assertEqual(a.get('/days?day=&point=').status_code,200)
        for bad in (f'day={future}','day=x','point=999999','point=x'): self.assertEqual(a.get('/days?'+bad).status_code,400,bad)
        self.assertEqual(w.get(f'/days?day={yday}').status_code,403)
        # Correcting yesterday's closing corrects today's opening, for this point only.
        self.assertEqual(save(a,{'day':yday,f'open_{bank}':'900',f'close_{bank}':'1010','cash_open':'400'}).status_code,303)
        self.assertIn('لم يُغلق بالكامل',a.get('/register').text)
        with app.connect() as c:
            s=app.latest_sheets(c,oid)[0]; self.assertEqual((s['w_open'],s['cash_open']),(121000,40000))
        self.assertEqual(save(a,{'day':yday,f'open_{bank}':'900',f'close_{bank}':'1000','cash_open':'400','cash_close':'500'}).status_code,303)
        # A new point is created with its own wallets and shows only those.
        self.assertEqual(send(a,'/management',{'action':'point','name':'Second'}).status_code,400)
        foreign=[x for x in range(1,200) if x not in ws.values()][0]
        self.assertEqual(send(a,'/management',{'action':'point','name':'Second','wallet':[bank,foreign]}).status_code,400)
        self.assertEqual(send(a,'/management',{'action':'point','name':'Second','wallet':[bank,sed]}).status_code,303)
        with app.connect() as c:
            second=c.execute("SELECT id FROM points WHERE org_id=? AND name='Second'",(oid,)).fetchone()[0]
            self.assertEqual(app.latest_sheets(c,oid)[0]['w_open'],120000)
            self.assertEqual(app.carried_balances(c,oid,second,day),({},None,False))
        page=a.get(f'/register?point_id={second}').text
        self.assertIn('Bankily',page); self.assertNotIn('Masrivi',page)
        two={'point_id':second,'day':day,'version':'0','cash_open':'10',f'open_{bank}':'40'}
        self.assertEqual(send(a,'/register',{**two,f'open_{ws["BIM"]}':'5'}).status_code,400)
        self.assertEqual(send(a,'/register',two).status_code,303)
        choose=lambda *ids:send(a,'/management',{'action':'point_wallets','id':second,'wallet':list(ids)}).status_code
        # Every screen of the point lists its two wallets and no other.
        self.assertEqual(send(a,'/management',{'action':'transactions','enabled':'1'}).status_code,303)
        hidden_ones=[n for n in ws if n not in ('Bankily','Sedad')]
        for path in ('/register?point_id=','/daily?point_id=','/entry?point_id=','/funding?point_id=','/days?point=','/ledger?point='):
            text=a.get(path+str(second)).text; self.assertIn('Bankily',text,path)
            for n in hidden_ones: self.assertNotIn(n,text,path+' '+n)
        overview=a.get('/').text; overview=overview[overview.index('تفاصيل المحافظ حسب نقطة الخدمة'):]
        for n in ws: self.assertEqual(f'<td>Second</td><td>{n}</td>' in overview,n in ('Bankily','Sedad'),n)
        for kind,path in (('cashin','/entry'),('wallet_add','/funding')):
            self.assertEqual(send(a,path,{'point_id':second,'kind':kind,'wallet_id':ws['BIM'],'amount':'1','fee':'0','note':'x'}).status_code,400)
        self.assertEqual(a.get('/entry?point_id=x').status_code,400)
        self.assertEqual(send(a,'/management',{'action':'transactions','enabled':'0'}).status_code,303)
        self.assertEqual(choose(sed),400)  # Bankily still holds 40 there
        self.assertEqual(choose(bank,ws['BIM']),303)
        # The register follows the new choice at once, and points switch in one click.
        page=a.get(f'/register?point_id={second}&day={day}').text
        self.assertIn('BIM',page); self.assertNotIn('Sedad',page)
        self.assertIn(f'<a href="/register?point_id={main}&amp;day={day}">',page); self.assertIn(f'<a href="/register?point_id={second}&amp;day={day}" class="on"',page)
        # A wallet left at 0 without a closing does not block the day once removed.
        old=(dt.date.fromisoformat(day)-dt.timedelta(days=3)).isoformat()
        def third_day():
            with app.connect() as c: return c.execute(app.SHEET_SQL+' AND s.point_id=? GROUP BY s.id,p.id',(oid,third)).fetchone(),app.carried_balances(c,oid,third,day)[2]
        self.assertEqual(send(a,'/management',{'action':'point','name':'Third','wallet':[bank,sed]}).status_code,303)
        with app.connect() as c: third=c.execute("SELECT id FROM points WHERE org_id=? AND name='Third'",(oid,)).fetchone()[0]
        self.assertEqual(send(a,'/register',{'point_id':third,'day':old,'version':'0','cash_open':'0','cash_close':'0',f'open_{bank}':'0',f'close_{bank}':'0',f'open_{sed}':'0'}).status_code,303)
        self.assertEqual((third_day()[0]['pending'],third_day()[1]),(1,True))
        self.assertEqual(send(a,'/management',{'action':'point_wallets','id':third,'wallet':[bank]}).status_code,303)
        self.assertEqual((third_day()[0]['pending'],third_day()[1]),(0,False))
        self.assertNotIn('Sedad',a.get(f'/register?point_id={third}').text)
        page=a.get(f'/point/{second}/wallets').text
        self.assertIn(f'value="{bank}" checked',page); self.assertNotIn(f'value="{sed}" checked',page)
        self.assertEqual(w.get(f'/point/{second}/wallets').status_code,403)
        # 1680 + 50 for the points, + 200 deposits counted once.
        self.assertIn('<td><strong>1,930.00</strong></td>',a.get('/').text)
        # Points: delete, restore, tenant isolation and preserved history.
        if other: self.assertEqual(send(a,'/management',{'action':'point_delete','id':other[0]}).status_code,400)
        self.assertEqual(send(w,'/management',{'action':'point_delete','id':main},'/register').status_code,403)
        self.assertEqual(a.get(f'/point/{main}/delete').status_code,200)
        self.assertEqual(send(a,'/management',{'action':'point_delete','id':main}).status_code,303)
        # Deposits outlive the point; its capital leaves the institution's (50+200).
        self.assertIn('<td><strong>250.00</strong></td>',a.get('/').text)
        self.assertEqual(w.get('/register').headers['location'],'/login')
        self.assertIn('Second',a.get('/register').text)
        for path in ('/','/management','/deposits','/ledger'): self.assertEqual(a.get(path).status_code,200,path)
        with app.connect() as c:
            wid=c.execute("SELECT id FROM users WHERE org_id=? AND role='worker'",(oid,)).fetchone()[0]
            self.assertEqual(c.execute('SELECT COUNT(*) FROM daily_sheets WHERE org_id=?',(oid,)).fetchone()[0],4)
        self.assertEqual(send(a,'/management',{'action':'toggle','user_id':wid}).status_code,400)
        # Adding the same name brings the point back with its history.
        self.assertEqual(send(a,'/management',{'action':'point','name':'النقطة الرئيسية','wallet':list(ws.values())}).status_code,303)
        self.assertIn('الربح المسجل',a.get(f'/register?point_id={main}').text)
        self.assertEqual(send(a,'/management',{'action':'toggle','user_id':wid}).status_code,303); login(w,'gamma','worker')
        # A point without any record is really removed.
        self.assertEqual(send(a,'/management',{'action':'point','name':'Unused','wallet':[bank]}).status_code,303)
        with app.connect() as c: unused=c.execute("SELECT id FROM points WHERE org_id=? AND name='Unused'",(oid,)).fetchone()[0]
        self.assertEqual(send(a,'/management',{'action':'point_delete','id':unused}).status_code,303)
        with app.connect() as c: self.assertIsNone(c.execute('SELECT 1 FROM points WHERE id=?',(unused,)).fetchone())

    def test_deposits_move_to_institution(self):
        # Deposits recorded per point by the previous release, as they were stored.
        signup('delta','Delta Institute')
        with app.transaction() as c:
            oid=c.execute("SELECT id FROM organizations WHERE code='delta'").fetchone()[0]
            p1=c.execute('SELECT id FROM points WHERE org_id=?',(oid,)).fetchone()[0]
            p2=c.execute("INSERT INTO points(org_id,name) VALUES(?,'P2') RETURNING id",(oid,)).fetchone()[0]
            uid=c.execute('SELECT id FROM users WHERE org_id=?',(oid,)).fetchone()[0]
            wid=c.execute('SELECT id FROM wallets WHERE org_id=? ORDER BY id',(oid,)).fetchone()[0]
            old='2026-01-05'
            def row(p,person,kind,cash,liability,reversal=None):
                return c.execute("INSERT INTO ledger(org_id,point_id,person_id,user_id,kind,amount,cash,float,liability,revenue,created,request_id,reversal_of) VALUES(?,?,?,?,?,?,?,0,?,0,?,?,?) RETURNING id",(oid,p,person,uid,kind,abs(cash),cash,liability,old+' 10:00:00',secrets.token_hex(16),reversal)).fetchone()[0]
            def who(p,name,phone): return c.execute('INSERT INTO people(org_id,point_id,name,phone) VALUES(?,?,?,?) RETURNING id',(oid,p,name,phone)).fetchone()[0]
            row(p1,None,'cash_add',50000,0)
            s1,s2=who(p1,'Same','11'),who(p2,'Same','11'); n1,n2=who(p1,'NoPhone',''),who(p2,'NoPhone','')
            row(p1,s1,'deposit',30000,30000); back=row(p1,s1,'refund',-10000,-10000); row(p1,s1,'reverse',10000,10000,back)
            row(p2,s2,'deposit',5000,5000); row(p1,n1,'deposit',100,100); row(p2,n2,'deposit',200,200)
            sid=c.execute("INSERT INTO daily_sheets(org_id,point_id,day,cash_open,cash_close,created,updated,updated_by,request_id) VALUES(?,?,?,0,80100,?,?,?,'x') RETURNING id",(oid,p1,old,old+' 20:00:00',old+' 20:00:00',uid)).fetchone()[0]
            c.execute('INSERT INTO daily_sheet_items(org_id,sheet_id,wallet_id,opening,closing,profit) VALUES(?,?,?,0,0,0)',(oid,sid,wid))
            before=tuple(c.execute('SELECT COUNT(*),SUM(cash),SUM(liability) FROM ledger WHERE org_id=?',(oid,)).fetchone())
        app.initdb(); app.initdb()
        with app.connect() as c:
            box=app.deposit_box_id(c,oid)
            self.assertEqual(tuple(c.execute('SELECT COUNT(*),SUM(cash),SUM(liability) FROM ledger WHERE org_id=?',(oid,)).fetchone()),before)
            self.assertEqual([app.wallet_state(c,oid,p)[1:] for p in (p1,p2,box)],[(50000,0),(0,0),(35300,35300)])
            people={r['name']:app.balances(c,oid,box,None,r['id'])[2] for r in c.execute('SELECT * FROM people WHERE org_id=?',(oid,))}
            self.assertEqual(people,{'Same':35000,'NoPhone':100,'NoPhone — P2':200})
            self.assertEqual(c.execute('SELECT COUNT(*) FROM deposit_origins WHERE org_id=?',(oid,)).fetchone()[0],6)
            # Possible double count is flagged until the box is counted again.
            self.assertEqual([app.deposits_left_in_box(c,oid,p) for p in (p1,p2)],[30100,0])
            sheet=c.execute('SELECT * FROM daily_sheets WHERE id=?',(sid,)).fetchone()
            self.assertEqual(app.old_deposits_net(c,oid,p1,sheet),30100)
        with app.transaction() as c:
            c.execute("INSERT INTO daily_sheets(org_id,point_id,day,cash_open,cash_close,created,updated,updated_by,request_id) VALUES(?,?,?,80100,50000,'','9999-01-01 00:00:00',?,'y')",(oid,p1,app.today(),uid))
            self.assertEqual(app.deposits_left_in_box(c,oid,p1),0)

    def test_previous_schema_migration(self):
        # Previous release did not have subscription columns; existing accounts stay active.
        old=app.DB; old_url=app.DATABASE_URL
        with tempfile.TemporaryDirectory() as tmp:
            try:
                app.DB=Path(tmp)/'old.sqlite3'; app.DATABASE_URL=''
                with app.connect() as c:
                    c.execute('CREATE TABLE organizations(id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL, created TEXT NOT NULL)')
                    c.execute("INSERT INTO organizations(code,name,created) VALUES('old','Existing Org','2026-01-01')")
                app.initdb(); app.initdb()
                with app.connect() as c:
                    o=c.execute("SELECT * FROM organizations WHERE code='old'").fetchone()
                    self.assertEqual(o['status'],'active'); self.assertIsNone(o['subscription_until']); self.assertEqual(o['tx_enabled'],0)
                    self.assertEqual({r[0] for r in c.execute('SELECT name FROM wallets WHERE org_id=?',(o['id'],))},set(app.DEFAULT_WALLETS))
            finally: app.DB=old; app.DATABASE_URL=old_url

if __name__=='__main__': unittest.main()
