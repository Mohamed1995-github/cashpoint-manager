# استضافة التطبيق على الإنترنت

الخيار المضاف في هذه النسخة: Render + Neon، انظر `RENDER_NEON.md`. يعمل الخيار أدناه أيضاً عند استخدام SQLite محلياً على الاستضافة.

## PythonAnywhere — تجربة مجانية مشروطة

تدعم PythonAnywhere استضافة FastAPI عبر ASGI بميزة تجريبية، وتوضح أن السعر طويل الأجل لهذه الميزة لم يُحسم بعد. لا يمكن ضمان إتاحتها مجاناً لحسابك. الخطة المجانية العادية محدودة بتخزين 512 MiB وعامل ويب واحد، مع انتهاء التطبيق بعد شهر. استخدم هذا الخيار للتجربة فقط، لا لأموال حقيقية.

راجع:
- https://help.pythonanywhere.com/pages/ASGICommandLine/
- https://help.pythonanywhere.com/pages/FreeAccountsFeatures/

1. أنشئ حساباً على https://www.pythonanywhere.com/ ثم ارفع الملف ZIP في Files وافتح Bash Console.
2. فك الضغط في مجلد المنزل (مع تعديل اسم الملف إذا اختلف):

```bash
cd ~
unzip CashPoint_Manager_MultiOrg.zip
cd ~/CashPoint_Manager
mkvirtualenv cashpoint --python=python3.11
pip install -r requirements.txt
python app.py platform-admin
```

3. أنشئ API token من صفحة حسابك حسب شرح PythonAnywhere الرسمي، ثم من Bash Console ثبّت أداة `pa`:

```bash
pip install --upgrade pythonanywhere
```

4. استخدم الأمر التالي بتبديل `YOURUSERNAME` باسم حسابك (استخدم النطاق `.eu.pythonanywhere.com` إن كان الحساب أوروبياً). تحقق أولاً من إتاحة ASGI لحسابك. التطبيق يحفظ SQLite تلقائياً داخل مجلد `data`؛ لا تستخدم قاعدة بيانات اختبار أو مجلداً مؤقتاً.

```bash
pa website create --domain YOURUSERNAME.pythonanywhere.com --command 'env CASHPOINT_SECURE_COOKIE=1 /home/YOURUSERNAME/.virtualenvs/cashpoint/bin/uvicorn --app-dir /home/YOURUSERNAME/CashPoint_Manager --uds ${DOMAIN_SOCKET} app:app'
```

5. افتح `https://YOURUSERNAME.pythonanywhere.com/` وأنشئ مؤسسة تجريبية. ثم افتح `https://YOURUSERNAME.pythonanywhere.com/platform/login` بحساب مدير المنصة الخاص بك وفعّل المؤسسة بتاريخ صلاحية تجريبي. اختبر الإيقاف والتجديد من لوحة الاشتراكات. تحقق من HTTPS ومن بقاء البيانات بعد إعادة التشغيل، وأن أصحاب الحسابات لا يستطيعون رؤية حسابات غيرهم. لا تدخل بيانات حقيقية أثناء التجربة. حساب مدير المنصة لا يشارك مع مسؤولي المؤسسات أو العمال. الإدارة وإعادة التحميل وفق وثائق ASGI المذكورة أعلاه.
6. أنشئ نسخة احتياطية دورياً خارج الاستضافة؛ لا تنشر مجلد `data` أو ترفع قاعدة البيانات إلى GitHub أو مجلد عام.

## بديل: خادم مؤهل للباقات المجانية

Oracle Cloud Always Free توفر موارد حساب وتخزين ضمن شروط وحدود محددة، لكن التسجيل والسعة وإتاحة الموارد ليست مضمونة. راجع https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm. ثبّت Python على Linux وشغّل Uvicorn على الواجهة المحلية، واستعمل reverse proxy مع HTTPS ونسخ احتياطي وتقييد الوصول. الخطة المجانية ليست ضماناً لتوفر مستمر أو عدم تغيير الشروط. لا تعرض الخادم أو بيانات مالية حقيقية قبل مراجعة أمنية وإعداد مراقبة ونسخ احتياطي مستمر.

لم يتم إنشاء حساب استضافة أو رفع التطبيق فعلياً؛ التعليمات أعلاه للتجربة بعد إنشاء حساب خاص بك.
