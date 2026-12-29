# رفع CashPoint Manager على Render + Neon (نسخة تجريبية)

## ما الذي تغير؟

- يدعم البرنامج SQLite محلياً (كما في النسخة السابقة) أو PostgreSQL عند ضبط `CASHPOINT_DATABASE_URL`.
- على Render يجب ضبط قاعدة بيانات PostgreSQL؛ لن يبدأ البرنامج بقاعدة SQLite مؤقتة قد تُمسح.
- لم يعد رابط دخول مدير المنصة يظهر في الصفحة العامة. المسار الخاص هو `/platform/login` ويطلب بيانات حساب المدير المستقل. إخفاء الرابط ليس بديلاً عن التحقق من الصلاحيات.
- لا ترفع `data/` أو نسخة قاعدة البيانات أو أي كلمة مرور إلى GitHub. ملف `.gitignore` يستبعد تلك الملفات.
- قاعدة Neon الجديدة تبدأ فارغة؛ لا تستورد النسخة تلقائياً أعمالك المخزنة محلياً. إذا كانت لديك بيانات حقيقية، احفظ نسخة احتياطية وأعد خطة ترحيل واختبار منفصلة قبل نقلها.

## 1. إعداد Neon

1. أنشئ حساباً في https://neon.com/ وافتح لوحة التحكم.
2. أنشئ مشروعاً جديداً باسم cashpoint (الخطة المجانية إذا كانت متاحة)، وقاعدة بيانات PostgreSQL.
3. اضغط Connect. انسخ **Connection String** للاتصال المباشر (أوقف Connection pooling مؤقتاً). تأكد أن السلسلة تحتوي على إعداد TLS مثل `sslmode=require` حسب الرابط المقدم من Neon. لا تنشر هذا الرابط؛ فهو يحتوي كلمة مرور قاعدة البيانات.
4. على جهاز Windows، افتح PowerShell داخل مجلد `CashPoint_Manager` من النسخة المحدثة، ونفذ:

```powershell
python.exe -m pip install -r requirements.txt
$env:CASHPOINT_DATABASE_URL = Read-Host "Paste the Neon DIRECT connection string"
python.exe app.py platform-admin
Remove-Item Env:CASHPOINT_DATABASE_URL
```

ألصق رابط Neon عند ظهور طلب الإدخال. عند تنفيذ `platform-admin` تُنشأ الجداول وتُنشئ حسابك الخاص في قاعدة Neon (وليس SQLite). كلمة مرور مدير المنصة منفصلة عن كلمة مرور Neon. إذا كنت قد أنشأت المدير في قاعدة Neon مسبقاً فلا تنشئه ثانية؛ استخدم `platform-reset` من جهازك الموثوق فقط عند الحاجة. لا ترسل بياناتك السرية في المحادثة.

## 2. رفع الكود إلى GitHub

أنشئ مستودعاً **خاصاً (Private)** على https://github.com/ باسم `cashpoint-manager`، فارغاً دون ملف README تلقائي. افتح PowerShell داخل مجلد `CashPoint_Manager` الذي يحتوي `app.py` و`requirements.txt` و`render.yaml`. إذا كان لديك Git مثبتاً:

```powershell
git init
git add .
git status
```

**توقف وتحقق من القائمة**: يجب ألا تشمل `data/` أو `.venv/` أو قاعدة SQLite أو مفاتيح أو ملفات سرية. بعد التحقق:

```powershell
git commit -m "CashPoint Manager"
git branch -M main
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/cashpoint-manager.git
git push -u origin main
```

استبدل `YOUR_GITHUB_USERNAME` باسمك. إذا كان المشروع مرتبطاً بمستودع سابق، حدّث المستودع الصحيح بدلاً من إنشاء مستودع جديد. امنح Render صلاحية الوصول إلى المستودع الخاص فقط.

## 3. إعداد Render

1. افتح https://dashboard.render.com/ وأنشئ New → Web Service، ثم اربطه بمستودع GitHub.
2. اختر الخطة Free إذا كانت متاحة، ولغة Python. اختر منطقة قريبة من Neon قدر الإمكان. إذا رفعت محتويات المجلد كما في الخطوة السابقة، اترك Root Directory فارغاً. إذا كان مجلد `CashPoint_Manager` نفسه داخل المستودع، ضع `CashPoint_Manager` في Root Directory.
3. استخدم هذه القيم:

| Setting | Value |
|---|---|
| Build Command | `pip install -r requirements.txt` |
| Start Command | `uvicorn app:app --host 0.0.0.0 --port $PORT` |
| Health Check Path | `/healthz` |

4. في Environment أضف المتغيرات التالية. من Neon اضغط Connect ثم فعّل Connection pooling للاتصال الخاص بتطبيق الويب وانسخ الرابط (المضيف يحتوي `-pooler`).

| Key | Value |
|---|---|
| `CASHPOINT_DATABASE_URL` | رابط Neon **pooled** السري الكامل |
| `CASHPOINT_SECURE_COOKIE` | `1` |
| `CASHPOINT_ALLOW_SIGNUP` | `1` |

لا تضع رابط Neon في GitHub أو `render.yaml`؛ ضعه في Environment فقط. يتوفر أيضاً `render.yaml` جاهز كبديل عند إنشاء Blueprint من المستودع، وسيطلب منك السر. لا تنشئ خدمتين بنفس المشروع دون داعٍ.

5. اضغط Deploy. بعد النجاح سيعطيك Render رابطاً مثل `https://cashpoint-manager-xxxx.onrender.com` (قد يختلف). افتحه مع HTTPS.

## 4. الروابط

- العملاء: `https://YOUR_SERVICE.onrender.com/login`
- تسجيل مؤسسة: `https://YOUR_SERVICE.onrender.com/signup`
- **مدير المنصة (رابط مباشر غير موجود في صفحة العملاء):** `https://YOUR_SERVICE.onrender.com/platform/login`

اختبر إنشاء مؤسسة، تفعيلها، حساب عامل، معاملة تجريبية، إيقاف المؤسسة وتجديد الاشتراك. أعد تشغيل الخدمة وتأكد من بقاء البيانات في Neon. لا تعط رابط Neon للمؤسسات أو تسجل بيانات مالية حقيقية في الاختبار.

## 5. الصيانة والأمان

- Render Free قد يتوقف عند الخمول ولا يوفر قرصاً دائماً، لذلك قاعدة Neon الخارجية ضرورية. للباقات المجانية حدود للمعالجة والتخزين والنقل والنسخ الاحتياطية، وقد تتغير. لا تضمن هذه الخطة خدمة مالية مستمرة.
- خادم ويب واحد وقاعدة PostgreSQL: يستخدم النظام قفلاً معاملاتيّاً على PostgreSQL لمنع صرف الرصيد مرتين بالتزامن والحفاظ على صلاحيات الاشتراك. هذا مناسب للاختبار مع عدد محدود من المستخدمين. لا تستخدمه على نطاق تجاري دون مراجعة مستقلة واختبارات حمل واستمرارية وإجراءات استرجاع البيانات.
- النسخ الاحتياطي من PostgreSQL باستخدام `pg_dump` أو آلية نسخ احتياطي مؤهلة في Neon عبر اتصال مباشر؛ تحفظ النسخة مشفرة وخارج المنصة، وتُختبر استعادتها. أمر `python app.py backup` للـSQLite فقط.
- تسجيل الاشتراكات والدفع يدوي؛ لا توجد بوابة دفع إلكتروني أو اتصال بتطبيقات المحافظ.
- إذا تم فقدان قاعدة Neon، لا يشكل كود GitHub نسخة احتياطية لبيانات المؤسسات.

المراجع الرسمية:
- https://render.com/docs/deploy-fastapi
- https://render.com/docs/free
- https://render.com/docs/configure-environment-variables
- https://neon.com/docs/connect/connection-pooling
- https://neon.com/docs/introduction/plans
