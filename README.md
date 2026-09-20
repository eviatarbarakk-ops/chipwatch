# 🔎 ChipWatch — מוניטור משרות סטודנט בשבבים (VLSI) בישראל

סורק את **מערכות הגיוס הרשמיות** של חברות השבבים בישראל, מזהה משרות חדשות / נסגרות,
מייצר דוח HTML "חי", ושולח **התראה לנייד** כשנפתחת משרה רלוונטית.

> **מה נשלח כהתראה לטלפון:** רק משרות **חדשות** בדרגה A/B (סטודנט). משרות שנסגרו
> מופיעות בדוח וב-`LATEST.md` אבל **לא** נשלחות כפוש — כדי לא לייצר רעש.
> אם אין חדש, לא נשלח כלום. **שקט = אין חדש, לא תקלה.**

```
chipwatch/
├── chipwatch.py      # הסורק + מנוע הדיפרנציאלי + התראות (stdlib בלבד, אין pip install)
├── config.json       # הגדרות: ערוצי התראה, מילות חיפוש, רשימת מעקב ב-Apple
├── report.html       # הדוח החי — מתרענן בכל ריצה (משרות חדשות מסומנות באדום)
├── LATEST.md         # סיכום הריצה האחרונה
└── data/
    ├── jobs_db.json  # מצב — אילו משרות כבר נראו (זה מה שמונע התראות כפולות)
    └── history.log   # היסטוריית ריצות
```

## הרצה ידנית

```bash
python3 chipwatch.py              # סריקה + דוח + התראה (רק אם יש חדש)
python3 chipwatch.py --init       # בניית baseline — לא שולח התראה על מה שכבר קיים
python3 chipwatch.py --dry-run    # בודק בלי לעדכן את ה-DB
python3 chipwatch.py --test-notify # בדיקה שערוץ ההתראה עובד
python3 chipwatch.py -v           # פירוט לפי מקור
```

## איך מקבלים התראה? (בחר אחד)

### 1. ntfy.sh — הכי פשוט, חינם, 2 דקות (פוש לנייד)
1. התקן את אפליקציית **ntfy** (Android / iOS / Web: https://ntfy.sh/app)
2. הירשם ל-topic: **`chipwatch-israel-8f3a21`** (או שנה לטופיק סודי משלך ב-`config.json`)
3. סיימת. כל משרה חדשה תצוץ כפוש בטלפון.

לבדיקה: `python3 chipwatch.py --test-notify`

### 2. Telegram (מומלץ כגיבוי)
1. פתח שיחה עם [@BotFather](https://t.me/BotFather) → `/newbot` → קח את ה-**token**
2. שלח הודעה כלשהי לבוט שלך, ואז פתח: `https://api.telegram.org/bot<TOKEN>/getUpdates` → קח את ה-**chat id**
3. מלא ב-`config.json`: `telegram_token`, `telegram_chat`

### 3. Discord / Slack
צור Webhook בשרת והדבק ב-`discord_webhook` / `slack_webhook`.

### 4. אימייל (SMTP)
מלא `email_to`, `smtp_host`, `smtp_port`, `smtp_user`, `smtp_pass` (לג'ימייל: App Password).

## איך גורמים לזה לרוץ לבד?

### אופציה א': GitHub Actions — חינם, 24/7, בלי מחשב דולק ⭐ מומלץ
1. צור repo פרטי, העלה את תיקיית `chipwatch/`
2. Settings → Secrets → הוסף את הסודות (למשל `NTFY_TOPIC`)
3. הקובץ `.github/workflows/chipwatch.yml` כבר מוכן — הוא רץ כל 6 שעות
4. חשוב: ה-DB (`data/jobs_db.json`) נשמר ב-commit אוטומטי בתוך ה-workflow

### אופציה ב': cron על מחשב / Raspberry Pi
```bash
crontab -e
0 8,14,20 * * *  cd ~/chipwatch && /usr/bin/python3 chipwatch.py >> data/cron.log 2>&1
```

### אופציה ג': בשרת הזה (הסביבה הנוכחית)
אני יכול להריץ את הסריקה **בכל פעם שתבקש** ("בדוק אם יש חדש") —
אבל שים לב: שרתים כאן לא נשארים דולקים בין הודעות להודעה, אז לתזמון אמיתי
השתמש באופציה א' או ב'.

## אילו מקורות נסרקים

| חברה | מערכת | אמינות |
|---|---|---|
| **Marvell** | Workday API | ✅ מלאה |
| **Intel** | Workday API | ✅ מלאה |
| **Apple** | jobs.apple.com + jobDetails API | ✅ מלאה (20 החדשות + רשימת מעקב) |
| **Qualcomm** | Eightfold sitemap | ✅ מלאה |
| **Micron** | Eightfold sitemap | ✅ מלאה |
| **Mobileye** | Lever API | ✅ מלאה |
| **Sandisk / WD** | SmartRecruiters API | ✅ מלאה |
| **Cisco** | Phenom sitemap | ✅ + זיהוי מודעות "איסוף קורות חיים" |
| **NVIDIA** | jobs.nvidia.com sitemap + Workday sitemap | ⚠️ **חלקי** |

### ⚠️ NVIDIA — המגבלה החשובה
ה-Workday של NVIDIA (שם יושבות משרות ה-Student שלהם) **חוסם גישה אוטומטית** (HTTP 405 לכל ניסיון API).
הסורק מחפיר אותן דרך ה-sitemap (שמכיל רק את 100 המשרות החדשות ביותר) — ולכן ייתכן שמשרת סטודנט
תחמוק. **השלמה חובה:** הגדר התראת לינקדאין ידנית:
https://il.linkedin.com/jobs/nvidia-student-jobs

## איך המשרות מדורגות

| דרגה | משמעות | האם שולח התראה |
|---|---|---|
| **A** | סטודנט/אינטרן **+** תחום שבבים | ✅ כן |
| **B** | סטודנט/אינטרן, לא תכנון שבבים | ✅ כן |
| **C** | תחום שבבים, לא מסומן סטודנט (ג'וניור/רגיל) | ❌ רק בדוח |
| **D** | לא רלוונטי | ❌ מוסתר |

## הוספת חברה חדשה
ב-`chipwatch.py`, הוסף פונקציית `src_*` שמחזירה רשימת dict-ים עם השדות:
`key, company, title, location, url, posted, hours, source`
והוסף אותה למילון `tasks` ב-`collect()`.
