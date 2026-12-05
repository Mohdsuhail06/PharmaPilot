# ربط الشاشات (P4) مع عقل الوكيل (P2)

هذا الملف لصاحب الشاشات. ما بتحتاج تفهم كيف الوكيل بيفكّر؛ بتحتاج بس **6 دوال**.

> خطة البناء الكاملة (الصفحات، الجدول لحد 15 ديسمبر، سيناريو العرض): [`P4_GUIDE.md`](P4_GUIDE.md).

كل البيانات بملف واحد: `data/app.db` (SQLite). الشاشة بتقرأ منه وبتكتب عليه عن طريق هاي الدوال فقط.

## قبل ما تبلش (مرة وحدة)
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
claude --version          # لازم يكون Claude Code مثبّت ومسجّل دخول على جهاز العرض
```
ما في مفتاح API. العقل الافتراضي هو Claude Code على اشتراك صاحب الجهاز.
بدون إنترنت؟ استخدم `brain="offline"` (قواعد ثابتة، نفس الاقتراحات لملفات المختبر).

## الدوال

```python
from pharmapilot_agent import store, config
from pharmapilot_agent.loop import run_goal

conn = store.connect(config.APP_DB)   # افتح اتصال لكل صفحة/طلب، وسكّره بعدين
```

| الدالة | لشو | بترجع |
|---|---|---|
| `run_goal(goal, source="ui", file_id=None, on_event=None, brain=None)` | صندوق "الهدف": شغّل الوكيل | `dict`: `run_id, status, final_text, action_ids, tool_calls, usage, cost_usd, seconds` |
| `store.list_actions(conn, status="pending")` | قائمة الاقتراحات اللي بتستنى موافقة | `list[dict]` |
| `store.decide_action(conn, action_id, "approve" \| "reject", user, role, note=None)` | زر موافقة/رفض | الاقتراح بعد التعديل |
| `store.execute_action(conn, action_id)` | زر "نفّذ" بعد الموافقة | الاقتراح مع `execution_result` |
| `store.get_run(conn, run_id)` | صفحة "شو عمل الوكيل" (كل خطوة) | `dict` فيه `steps` |
| `store.list_runs(conn, limit=20)` | سجل التشغيلات | `list[dict]` |

### 1) صندوق الهدف
```python
import streamlit as st

goal = st.text_input("شو بدك من الوكيل؟")
if st.button("ابدأ") and goal:
    box = st.status("الوكيل شغّال...")
    def show(event):                              # بتنادى مع كل خطوة
        if event["type"] == "tool_call":
            box.write(f"🔧 {event['name']}")
    result = run_goal(goal, source="ui", on_event=show)
    st.markdown(result["final_text"])
    st.caption(f"{result['tool_calls']} أدوات · {result['seconds']} ث · اقتراحات: {result['action_ids']}")
```
- `run_goal` **ما بترمي خطأ أبداً**. إذا صار إشي: `status` بتكون `failed` أو `stopped` والسبب بـ `final_text`.
- التشغيل بياخد بين 15 و60 ثانية تقريباً (الحد الأقصى 240).
- أنواع الأحداث بـ `on_event`: `run_started`, `tool_call`, `text`, `run_finished`.

### 2) شاشة الموافقات
```python
for a in store.list_actions(conn, status="pending"):
    with st.expander(f"#{a['id']} {a['title']}  ·  يحتاج {a['required_role']}"):
        st.write(a["rationale"]); st.json(a["payload"]); st.write(a["evidence"])
        if st.button("موافقة", key=f"ok{a['id']}"):
            try:
                store.decide_action(conn, a["id"], "approve", user=current_user, role=current_role)
                store.execute_action(conn, a["id"])
            except PermissionError:
                st.error("دورك ما بيسمح تقرر بهذا الاقتراح")
```

### الأدوار (مين بيوافق على شو)
| نوع الاقتراح | الدور المطلوب | لما ينفَّذ |
|---|---|---|
| `purchase_order` | `procurement` | ينكتب بجدول `purchase_orders` |
| `qa_alert` | `qa_manager` | إيميل بجدول `outbox` |
| `hplc_retest` | `qc_supervisor` | إيميل بجدول `outbox` |
| `data_correction` | `qc_supervisor` | إيميل بجدول `outbox` |
| `formulation_review` | `rnd_lead` | إيميل بجدول `outbox` |

### 3) الإيميلات (شغلتك)
التنفيذ بيحط الإيميل بجدول `outbox` بحالة `queued`. إنت بتبعته (SMTP أو بس بتعرضه بالعرض)، وبعدين:
```python
conn.execute("UPDATE outbox SET status='sent' WHERE id=?", (row_id,)); conn.commit()
```
العناوين دايماً `@pharmapilot.local` (الوكيل ممنوع يختار عنوان برّا).

## قواعد لازم تلتزم فيها
1. **لا تكتب على `data/pharmapilot.db`** (قاعدة المصنع). هي للقراءة فقط.
2. لا تغيّر `status` بالاقتراحات بإيدك؛ استعمل `decide_action` و `execute_action` (فيهم فحص الدور ومنع التنفيذ مرتين).
3. تسجيل الدخول والأدوار الحقيقية عندك: إنت اللي بتعطي `user` و `role` الصح.
4. الفحص اليومي للملفات: `python -m jobs.run_daily` (بيقرأ `data/inbox`). الشاشة بس بتعرض النتايج.

## تجربة سريعة بدون شاشة
```powershell
python -m pharmapilot_agent run "هل نقدر نصنع 200000 حبة Paracetamol 500 mg بتاريخ 2026-12-01؟"
python -m pharmapilot_agent actions --status pending
python -m pharmapilot_agent decide 1 approve --user ali --role procurement
python -m pharmapilot_agent execute 1
python -m pharmapilot_agent trace 1
```

## ملاحظات مهمة
- **الشاشة تشتغل محلياً على جهاز العرض** (`streamlit run ...` على لابتوب صاحب الحساب). لا تحطها على سيرفر مشترك
  وهي على `claude_code`: كل المستخدمين رح يستعملوا حساب Claude تبع صاحب الجهاز، وهذا مش مسموح للاستضافة.
  لسيرفر مشترك: `PHARMAPILOT_BRAIN=api` (مفتاح API) أو `offline`.
- أحداث `on_event` فيها اسم الأداة بس، مش نتيجتها. لعرض النتائج والأخطاء استعمل `store.get_run(conn, run_id)["steps"]` بعد التشغيل.
- `action_ids` ممكن تحتوي اقتراح قديم لسا مفتوح (نفس الاقتراح ما بينحفظ مرتين).
- `cost_usd` مع `claude_code` = تكلفة تقديرية لو كان API؛ الاشتراك ما بيدفع لكل تشغيل.
