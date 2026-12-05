# دليل P4: كيف تبني الشاشات خطوة خطوة

**شغلتك:** واجهة Streamlit بتخلّي الحكّام يشوفوا الوكيل وهو بيشتغل، وبتخلّي الإنسان يوافق أو يرفض، وبتبعت الإيميلات، وبتكتب README التشغيل.
**مش شغلتك:** التفكير والحسابات والأمان. هذول جاهزين بـ `pharmapilot_agent/` (P2) و `pharmapilot_tools/` (P3).

> الدوال اللي رح تستعملها مشروحة بالتفصيل بـ [`P4_INTERFACE.md`](P4_INTERFACE.md). هذا الملف هو **خطة البناء**.

---

## 0) جهّز جهازك (نص ساعة)
```powershell
git clone https://github.com/Mohdsuhail06/PharmaPilot.git
cd PharmaPilot
git checkout main                   # فيه كل الشغل: البيانات + الحسابات + العقل
git checkout -b ui-screens          # فرعك إنت، كل شغلك عليه
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install streamlit
python -m pytest -q                 # لازم كله ينجح قبل ما تبلش
python -m jobs.run_daily --brain offline   # فحص ملفات المختبر بدون Claude: لازم يطلع 6 اقتراحات
```
- بعد ما تتأكد إنه `streamlit` شغّال، ضيفه لـ `requirements.txt` بنسخة ثابتة (مثلاً `streamlit==` + النسخة اللي بيطلعها `pip show streamlit`).
- `offline` (`PHARMAPILOT_BRAIN=offline`) بيفحص **ملفات المختبر بس**. الأسئلة الحرّة (مثل M1) بترجع `failed` مع رسالة "Offline mode can only check lab files". هذا طبيعي؛ اعرض الرسالة.
- لصفحة الهدف إنت محتاج Claude Code مسجّل دخول على جهازك، أو جرّبها على جهاز العرض (لابتوب محمد) بالعقل `claude_code`.

## 1) ترتيب الملفات
```
app/
  Home.py                 # الصفحة الرئيسية + اختيار المستخدم
  common.py               # اتصال قاعدة البيانات + المستخدم الحالي (مشترك لكل الصفحات)
  pages/
    1_Ask_the_agent.py    # صندوق الهدف
    2_Lab_files.py        # رفع ملف مختبر + الفحص اليومي
    3_Approvals.py        # الموافقات حسب الدور
    4_Agent_trace.py      # شو عمل الوكيل خطوة خطوة
    5_Outbox.py           # الإيميلات
tests/test_app_smoke.py   # اختبار بسيط إنه الصفحات بتفتح
```
التشغيل: `streamlit run app/Home.py`

## 2) `app/common.py`: الأساس
```python
"""Shared helpers for all Streamlit pages."""
from contextlib import closing
import streamlit as st
from pharmapilot_agent import config, store

# Demo users (no passwords in the demo; say this honestly in the README)
USERS = {
    "Sara (QA manager)": ("sara", "qa_manager"),
    "Omar (QC supervisor)": ("omar", "qc_supervisor"),
    "Lina (Procurement)": ("lina", "procurement"),
    "Yousef (R&D lead)": ("yousef", "rnd_lead"),
    "Planner (no approvals)": ("planner", "planner"),
}

def conn():
    """Open app.db for one page render; use with closing(...)."""
    return closing(store.connect(config.APP_DB))

def current_user() -> tuple[str, str]:
    """Return (user, role) chosen in the sidebar."""
    label = st.sidebar.selectbox("المستخدم", list(USERS), key="user")
    return USERS[label]
```

## 3) الصفحات (بالترتيب، كل وحدة لحالها، وجرّبها قبل ما تنتقل)

### صفحة 1: صندوق الهدف (أهم صفحة بالعرض)
- مربع نص + 3 أزرار أمثلة جاهزة (زر بيعبّي المربع):
  - M1: `هل نقدر نصنع 200000 حبة Paracetamol 500 mg بتاريخ 2026-12-01؟`
  - M2: `Check HPLC run 7844 and tell me if its results can be trusted.`
  - M3: `Give me the verified dossier for montelukast sodium and any regulatory concerns.`
- كود `run_goal` مع `on_event` موجود بـ `P4_INTERFACE.md` قسم 1. اعرض اسم كل أداة لحظة ما الوكيل يستعملها (هذا اللي بيقنع الحكام إنه وكيل مش سكربت).
- تحت التقرير: عدد الأدوات، الثواني، أرقام الاقتراحات مع رابط/زر لصفحة الموافقات.
- `run_goal` بياخد 15 إلى 60 ثانية. استعمل `st.status` حتى ما يبين إنه علّق.

### صفحة 2: ملفات المختبر
```python
import shutil
from functools import partial
from pathlib import Path
from jobs.run_daily import run_daily
from pharmapilot_agent.loop import run_goal

up = st.file_uploader("ارفع ملف مختبر", type=["csv", "xlsx"])
if up and st.button("افحص الملف"):
    dest = config.INBOX / Path(up.name).name          # Path(...).name: never trust folders in the name
    dest.write_bytes(up.getvalue())
    with conn() as c:
        info = store.register_file(c, dest)
    result = run_goal(f"Check lab file {dest.name}: find problems and propose the needed actions.",
                      source="ui", file_id=info["file_id"])

if st.button("شغّل الفحص اليومي الآن"):
    reports = run_daily(config.INBOX, config.APP_DB, config.FACTORY_DB,
                        partial(run_goal, app_db=config.APP_DB, factory_db=config.FACTORY_DB))
    st.json(reports)
```
- جدول تحته من `store.list_files(c)`: اسم الملف، انفحص ولا لأ، رقم التشغيل.
- الملف المكرر (نفس المحتوى) ما بينفحص مرتين. هذا مقصود؛ اعرض "already processed".

### صفحة 3: الموافقات (نقطة الإنسان، مهمة جداً للحكام)
- اعرض الاقتراحات `pending` تبعت **دور المستخدم الحالي** أولاً، والباقي تحت (رمادي، بدون أزرار).
- لكل اقتراح: العنوان، `rationale`، `evidence` (قائمة)، `payload` (جدول)، الدور المطلوب.
- زرين: **موافقة** و **رفض** + خانة ملاحظة. بعد الموافقة نادِ `execute_action` واعرض `execution_result`.
- لو المستخدم دوره غلط: `decide_action` بترمي `PermissionError`. اعرضها كرسالة واضحة، ولا تخبّي الزر (خلّي الحكام يشوفوا إنه النظام بيرفض).
- قسم ثاني: الاقتراحات اللي انقررت (`approved`, `rejected`, `executed`) مع مين قرر ومتى.

### صفحة 4: سجل الوكيل
- `store.list_runs(c)` كجدول: الهدف، الحالة، الأدوات، الوقت، التكلفة.
- اختيار تشغيل ← `store.get_run(c, run_id)["steps"]`: لكل خطوة الاسم، المدخلات، المخرجات (داخل `st.expander`)، الوقت بالـ ms. الخطوات `error` بلون أحمر.
- اكتب تحت التكلفة: "تكلفة تقديرية لو كان API؛ على الاشتراك ما في فاتورة لكل تشغيل".

### صفحة 5: الإيميلات (Outbox)
```python
rows = c.execute("SELECT * FROM outbox ORDER BY id DESC").fetchall()
```
- جدول بالإيميلات: لمين، الموضوع، النص، الحالة (`queued` / `sent` / `failed`).
- زر "ابعت": إذا في إعدادات SMTP بـ `.env` ابعت فعلياً، وإذا لا اعرض الإيميل وعلّمه `sent` مع ملاحظة "demo".
```python
import os, smtplib
from email.message import EmailMessage

def send(row) -> None:
    """Send one outbox row with SMTP settings from .env (never hard-code them)."""
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]; msg["To"] = row["to_addr"]
    msg["Subject"] = row["subject"]; msg.set_content(row["body"])
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587"))) as s:
        s.starttls(); s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"]); s.send_message(msg)
```
- ضيف `SMTP_HOST=`, `SMTP_PORT=`, `SMTP_USER=`, `SMTP_PASSWORD=`, `SMTP_FROM=` لـ `.env.example` (فاضيين). **لا ترفع `.env` أبداً.**
- العناوين كلها `@pharmapilot.local` (عناوين وهمية). للعرض الأحسن: علّم `sent (demo)` واعرض الإيميل على الشاشة.

## 4) اختبار بسيط للصفحات
```python
"""Smoke test: every page renders without an exception (offline brain, temp app.db)."""
from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

PAGES = sorted(Path("app/pages").glob("*.py")) + [Path("app/Home.py")]

@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_renders(page, tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_APP_DB", str(tmp_path / "app.db"))
    monkeypatch.setenv("PHARMAPILOT_BRAIN", "offline")
    at = AppTest.from_file(str(page)).run(timeout=30)
    assert not at.exception
```

## 5) README (قسمك)
ضيف قسم "تشغيل الواجهة" بالـ README فيه بالضبط:
1. المتطلبات: Python 3.13، و Claude Code مثبّت ومسجّل دخول (أو `PHARMAPILOT_BRAIN=offline`).
2. أوامر التثبيت (قسم 0 فوق) و `streamlit run app/Home.py`.
3. المستخدمين التجريبيين وأدوارهم، وإنه ما في كلمات سر بالعرض (تسجيل دخول حقيقي = عمل مستقبلي).
4. لقطة شاشة لكل صفحة.

## 6) قواعد
1. **لا تعدّل** `pharmapilot_agent/` ولا `pharmapilot_tools/` ولا `jobs/`. محتاج تغيير؟ احكي مع P2 (محمد).
2. لا تكتب على `data/pharmapilot.db`. ولا تغيّر حالة الاقتراحات بإيدك؛ بس `decide_action` و `execute_action`.
3. لا ترفع `data/app.db` ولا `.env` (موجودين بـ `.gitignore`).
4. الشاشة على لابتوب العرض بس، مش على سيرفر مشترك (السبب بـ `P4_INTERFACE.md`).
5. commits صغيرة، رسالة واضحة بالإنجليزي، وكل يوم `git push` لفرع `ui-screens`.

## 7) الجدول لحد 15 ديسمبر
| اليوم | الشغل | خلص لما |
|---|---|---|
| 6 ديسمبر | قسم 0 + `common.py` + صفحة 1 | سؤال M1 بيطلع تقرير وأسماء الأدوات بتبيّن |
| 7 ديسمبر | صفحة 3 (الموافقات) | موافقة بالدور الصح بتنفّذ؛ الدور الغلط بينرفض |
| 8 ديسمبر | صفحة 2 (ملفات المختبر) | رفع `2026-11-25_hplc_lab2.csv` بيطلع 3 اقتراحات |
| 9 ديسمبر | صفحة 4 + صفحة 5 | كل خطوة بتبيّن؛ الإيميل بيتعلّم `sent` |
| 10 ديسمبر | اختبار الصفحات + README | `python -m pytest -q` كله ينجح |
| 11 ديسمبر | تجربة كاملة على لابتوب العرض + تصليحات | سيناريو العرض (تحت) بيمشي بدون أخطاء |
| 12 ديسمبر | PR من `ui-screens` إلى `main` | محمد راجعه ودمجه |

## 8) سيناريو العرض (للفيديو)
1. صفحة 1: سؤال M1 بالعربي ← الأدوات بتظهر ← "ما بنقدر، نقص Povidone 0.36 kg" ← اقتراح طلب شراء.
2. صفحة 3 كـ **Sara (QA)**: محاولة توافق على طلب الشراء ← **مرفوض** (الدور غلط).
3. نفس الصفحة كـ **Lina (Procurement)**: موافقة ← تنفيذ ← رقم PO.
4. صفحة 2: زر "شغّل الفحص اليومي الآن" ← ملفين ← 6 اقتراحات (3 من `hplc_lab2.csv`: SST فاشل، تشغيل HPLC مش معروف، صف مكرر؛ و3 من `stability_export.xlsx`: OOS، OOT، قيمة ناقصة). الملف النظيف ما بيطلّع إشي.
5. صفحة 3 كـ **Sara**: موافقة على تنبيه OOS ← صفحة 5: الإيميل لـ `qa.manager@pharmapilot.local`.
6. صفحة 4: سجل التشغيل خطوة خطوة (الشفافية).

## ✅ جاهز لما
- [ ] `streamlit run app/Home.py` بيفتح الـ5 صفحات بدون أخطاء.
- [ ] السيناريو فوق بيمشي كامل على لابتوب العرض بالعقل `claude_code`، وخطوة 4 (ملفات المختبر) بتمشي كمان بـ `offline` (خطة احتياط بدون إنترنت).
- [ ] الدور الغلط بينرفض على الشاشة.
- [ ] الإيميلات بتطلع بالـ Outbox وبتتعلّم `sent`.
- [ ] `python -m pytest -q` كله ينجح (اختبارات الوكيل + اختبار الصفحات).
- [ ] README فيه قسم التشغيل ولقطات الشاشة.
- [ ] ما في أسرار (`.env`) ولا `app.db` بالريبو.
