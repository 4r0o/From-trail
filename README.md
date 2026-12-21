# Frok Trial Bot — بوت ديسكورد لإصدار أكواد التجربة

بوت شخصي لسيرفر Frok فقط: صاحبه (`1254554467827847343`) يكتب `/trial` في أي قناة بالسيرفر،
يولّد البوت كود `FROK-TRIAL-XXXXXXXXXX` ويحفظه في Neon Postgres
(14 يوم من تاريخ الإصدار، 5 فيديوهات) ويرد بنفس الرسالة اللي فيها الكود.
الموقع يقرأ نفس الجدول عند التفعيل والاستهلاك — الكود يُربط بأول جهاز يفعّله، والعدّاد على السيرفر.

```
[أنت]  /trial في سيرفر Frok (1550044448229167136) — أو قناة التذاكر، براحتك
   │
   ▼
[Render free web service]  ── INSERT ──▶  [Neon Postgres bot]  ◀── SELECT/UPDATE ──  [الموقع على Vercel]
   (healthcheck على :PORT)                      (frok_trials)                        (api/trial/*)
              └── POST /api/trial/import (موقّع) ──────────────▶ [Neon Postgres الموقع] (frok_trials)
```

## تحديث 2026-12-21 — أزرار القبول والرفض على إشعارات التعاون — إصدار `2026-12-21-collab-buttons`

- إشعار طلب التعاون في القناة (`1579831222010511471`) صار فيه **زرّان**:
  - **قبول ✅** (`collab:accept:<REF>`): يستدعي `POST /api/collab/review {status:"accepted", reviewer_id}` → الموقع يمنح العضو رتبة **FROK Customer** فعلياً عبر Discord API (`grantBuyerRole`)، وبعدها تُعدَّل رسالة الطلب وتُضاف فيها خانة «📌 القرار» بالنتيجة (وتُزال الأزرار) ويرد البوت للمالك برسالة مؤقتة.
  - **رفض ❌** (`collab:reject:<REF>`): يفتح **Modal** يطلب «سبب الرفض» (إجباري، حتى 500 حرف) → يُرسل `{status:"rejected", reason}` → يُحفظ السبب في العمود `reject_reason` وتُحدَّث رسالة الطلب بخانة «📌 القرار: مرفوض + السبب».
- الأزرار تعمل للمالك فقط (`OWNER_USER_ID`)؛ أي شخص ثاني يضغطها يأخذ رد مؤقت «هذا الزر مخصص لصاحب السيرفر فقط». وإذا فشل منح رتبة FROK Customer (العضو خارج السيرفر أو رتبة البوت أقل) لا يُقبل الطلب ويظهر للمالك كود الخطأ لإصلاحه وإعادة المحاولة. الطلب المقبول ما يمكن رفضه من نفس الزر.
- أمر `/collab-review` صار يقبل خيار `reason:` ويطلب السبب عند `status:rejected`، وعند `status:accepted` يمنح الرتبة أيضاً (نفس مسار الموقع).
- `GET /version` صار يرجع `version: "2026-12-21-collab-buttons"` و`collab_buttons: true`.
- الموقع: `lib/collab.js` (`acceptApplication` / `rejectApplication` / `getApplicationByRef` / أعمدة `reject_reason`, `reviewed_by`, `reviewed_at`, `role_granted`, `role_error`) و`api/[...path].js` (`/api/collab/review`).

## تحديث 2026-12-21 — طلبات التعاون (collab) — إصدار `2026-12-21-collab`

- أمران جديدان للمالك فقط وداخل سيرفر Frok فقط:
  - `/collab` — يعرض آخر **8 طلبات تعاون قيد المراجعة** (رقم الطلب، يوزر ديسكورد، رابط TikTok، مجال المحتوى، المتابعين/المشاهدات، هل يسألون عن الجودة).
  - `/collab-review ref:<CLB-00001> status:<accepted|rejected|pending>` — يحدّث حالة الطلب (قبول / رفض / إرجاع لقيد المراجعة).
- البوت يكلّم الموقع عبر endpoints موقّعة بنفس `FROK_TRIAL_SYNC_SECRET`:
  - `GET {FROK_SITE_API}/api/collab/list?status=pending&limit=8`
  - `POST {FROK_SITE_API}/api/collab/review` بالجسم `{ref, status}`
- إشعارات الطلبات الجديدة تُرسل من الموقع مباشرة إلى قناة ديسكورد (`1579831222010511471`) عبر توكن البوت (`DISCORD_BOT_TOKEN` في Vercel)، فما تعتمد على صحة نسخة Render.
- `GET /version` على خدمة البوت يرجّع `{ok, version, commands, collab_bridge}` للتأكد من وصول النشر (بجانب `/` health).

## تحديث 2026-12-21 — فحص دوري للرتب والاشتراكات (كل 5 دقائق)

- البوت الآن يشغّل حلقة `tasks.loop` داخل العملية (`subscription_sync_loop`) كل **300 ثانية** (قابلة للتعديل عبر `FROK_SYNC_INTERVAL_SECONDS`) تستدعي `GET {FROK_SITE_API}/api/cron/subscriptions` وتعيد:
  - تمديد/تأكيد رتب Plus/Premium لأصحاب الاشتراكات النشطة (وإزالة الرتبة الغلط إن وجدت).
  - تحويل أعضاء ديسكورد اللي عندهم رتبة Premium/Plus بدون صف اشتراك إلى اشتراك مؤقت (Premium 180 يوم / Plus 30 يوم + 100 كردت فورية) — ما عدا المشترين القدامى (مدى الحياة) وأصحاب الصفوف المنتهية.
  - إزالة رتب Plus/Premium من الصفوف المنتهية، وفرض سقف **180 يوم كحد أقصى** لرتبة/باقة Premium من تاريخ بدايتها.
  - الأعضاء بدون رتبة مدفوعة يبقون على مسار التجربة المجانية العادي.
- **✅ حالة النشر (2026-12-21):** البوت منشور على Render (`frok-trial-bot`) من ريبو GitHub `4r0o/From-trail` (كوميت `2ba354c`) مع متغيرات صحيحة (`DISCORD_TOKEN` = توكن FROK HELPER الحالي، `FROK_TRIAL_SYNC_SECRET` = القيمة المطابقة لـ Vercel، `DATABASE_URL` = قاعدة Neon الخاصة بالبوت). اللوق يبيّن `slash commands synced … as FROK HELPER` و`subscription sync loop started (every 300s)`، والفحص `https://frok-trial-bot.onrender.com/` يرجّع `frok-trial-bot ok`.
- **حماية نقطة النهاية:** `GET {FROK_SITE_API}/api/cron/subscriptions` صار يتطلب `x-frok-sync-secret` مطابقاً لـ `FROK_TRIAL_SYNC_SECRET` (البوت يرسله تلقائياً في كل طلب) أو `Authorization: Bearer CRON_SECRET` (كرون Vercel اليومي)؛ بدون ذلك يرجع 401. لذلك `FROK_TRIAL_SYNC_SECRET` في Render وVercel لازم يظلان متطابقين.
- متغير اختياري: `FROK_SYNC_INTERVAL_SECONDS=300`.

## القفل المطلق — البوت لا يخدم إلا سيرفرك وأنت

مبرمج داخل `bot.py` بقيم افتراضية (ولا تحتاج أي متغير بيئة إضافي):

| القفل | القيمة | المعنى |
|---|---|---|
| `GUILD_ID` | `1550044448229167136` | السيرفر الوحيد اللي يشتغل فيه البوت |
| `OWNER_USER_ID` | `1254554467827847343` | المستخدم الوحيد اللي يقدر يكتب `/trial` |

الضمانات:
1. **المزامنة مع guild فقط**: الأوامر تُرفع كـguild commands على سيرفر Frok فقط — ما تظهر في أي سيرفر ثاني حتى لو دعوتاه فيه.
2. **فحص تفاعلي قبل كل أمر**: أي تفاعل من خارج `GUILD_ID` → رد «هذا البوت يعمل داخل سيرفر Frok فقط.» (ephemeral).
3. **فحص المالك**: أي تفاعل من غير `OWNER_USER_ID` → رد «هذا الأمر غير متاح لك.» (ephemeral).
4. **طرد تلقائي من أي سيرفر غريب**: لو أحد شارك رابط البوت ودعاه لسيرفر ثاني، أول ما ينضم يطرد نفسه فورًا.
5. لا يمكن تغليط أي قيمة من الداخل (env override متاح كخيار ثانوي فقط، ليس جزءًا من التشغيل العادي).

كل شيء مجاني: Neon (مجاني بدون بطاقة) · Render free web service (500 ساعة/شهر) · UptimeRobot (مجاني) · موقع Vercel الحالي.

---

## الخطوة 1 — قاعدة البيانات Neon (مجاني) — ✅ تمت

أنشأناها سوا بـرابط `DATABASE_URL` المربوط بحساب Vercel. الجدول `frok_trials` جاهز.

## الخطوة 2 — تطبيق ديسكورد والبوت (٥ دقائق)

1. روح على https://discord.com/developers/applications → **New Application** → الاسم `Frok Trial` → Create.
2. من القائمة اليسرى: **Bot** → **Reset Token** → انسخ التوكن — هذا `DISCORD_TOKEN` (يظهر مرة وحدة فقط).
3. ما تحتاج أي **Privileged Gateway Intents** — اسيب الكل مقفولة.
4. **OAuth2 → URL Generator**:
   - Scopes: `bot` + `applications.commands`
   - Bot Permissions: `Send Messages` · `Send Messages in Threads` · `Create Private Threads` · `Embed Links` · `View Channels`
   - افتح **Generated URL** → اختر سيرفر Frok → Authorize.
   - (رابط الدعوة يشتغل لسيرفر Frok فقط بحكم القفل أعلاه.)

## الخطوة 3 — ريبو GitHub (٣ دقائق)

```powershell
cd frok-site\tools\trial-bot
git init; git add .; git commit -m "frok trial bot"; git branch -M main
git remote add origin https://github.com/<حسابك>/frok-trial-bot.git
git push -u origin main
```
ريبو **Private**. `.gitignore` يمنع أي `.env` يتسرب — التوكن ينحط في Render مباشرة.

## الخطوة 4 — Render: تشغيل البوت 24/7 (٥ دقائق)

1. https://render.com → سجل بحساب GitHub → **New + → Web Service** → ريبو `frok-trial-bot` → **Connect**.
2. الإعدادات:

| الحقل | القيمة |
|---|---|
| Name | `frok-trial-bot` |
| Region | الأقرب لك |
| Runtime | `Python 3` |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python bot.py` |
| Instance Type | **Free** |

3. **Environment Variables** — فقط متغيرين:

| Key | Value |
|---|---|
| `DISCORD_TOKEN` | التوكن من الخطوة 2 |
| `DATABASE_URL` | رابط Neon حق البوت (يقدر يختلف عن رابط الموقع) |
| `FROK_SITE_API` | `https://f4k.vercel.app` |
| `FROK_TRIAL_SYNC_SECRET` | نفس القيمة الموضوعة في Vercel (بدون ما نعرضها هنا) |

> بعد كل `/trial` البوت يرسل الكود للموقع عبر `/api/trial/import`، فالكود يشتغل على f4k.vercel.app حتى لو كان البوت يكتب في قاعدة Neon ثانية. البوت يبقى المصدر الوحيد للاكواد.

4. **Create Web Service** — انتظر البناء. لما يطلع **Live** أخضر افتح `https://frok-trial-bot.onrender.com/` — لازم تشوف `frok-trial-bot ok`.

### ⚠️ Render المجاني ينام بعد 15 دقيقة
أضف UptimeRobot: https://uptimerobot.com → New Monitor → `HTTP(s)` · URL `https://frok-trial-bot.onrender.com/` · كل **5 دقائق** → Create.

## الخطوة 5 — تجربة كاملة (checklist)

- [ ] داخل سيرفر Frok (أي قناة): اكتب `/trial` → يرد البوت خلال ثانيتين بالكود
- [ ] `/trial` من مستخدم غيرك → «هذا الأمر غير متاح لك.» (ephemeral)
- [ ] في سيرفر ثاني → البوت يطرد نفسه أو الأوامر ما تظهر
- [ ] Neon → `SELECT code FROM frok_trials ORDER BY created_at DESC LIMIT 1;`
- [ ] https://f4k.vercel.app → «كود التجربة» → فتح + حبة «المتبقي 5/5 فيديو · 14 يوم»
- [ ] حمّل 5 فيديوهات → العداد ينزل → 0/5 → الشاشة تقفل مع زر الشراء

## كلفة التشغيل

| الخدمة | الخطة المجانية |
|---|---|
| Neon | 0.5 GB تخزين — تتسبات ذاتيًا بين الطلبات، تصحى مع أول query |
| Render | 500 ساعة/شهر (يكفي شهر كامل بمراقبة UptimeRobot) |
| UptimeRobot | 50 مراقبة · 5 دقائق |
| موقع Vercel | الخطة الحالية |

## مشاكل شائعة

| العرض | السبب/الحل |
|---|---|
| `/trial` ما يظهر | تأكد أن البوت موجود في سيرفر Frok، وأنك في السيرفر الصحيح — المزامنة على guild فورية عادة |
| البوت طاف بعد ربع ساعة | UptimeRobot ما مفعّل — أضف المراقبة |
| `/trial` من حساب ثاني مايرد هكذا | المطلوب — البوت مغلق على مالك السيرفر فقط |
| الموقع يقول «خدمة التجربة غير مفعلة» | `DATABASE_URL` غير مضبوط على Vercel Production |
| الموقع يقول «كود مربوط بجهاز آخر» | صحيح — الكود يربط أول جهاز فقط |
