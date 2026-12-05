# عقل PharmaPilot (P2): كيف يشتغل الوكيل

## الفكرة بسطر
المستخدم يعطي **هدف** (مش خطوات). Claude (`claude-opus-5-5`) يقرّر أي أداة يستخدم وبأي ترتيب.
**كل الحسابات** تعملها دوال Python ثابتة (P3). الوكيل **ما بيقدر ينفّذ إشي**؛ بس **يقترح**،
والاقتراح ما بيتنفّذ إلا بعد موافقة إنسان بالدور الصحيح.

```
هدف  ->  Claude  ->  أدوات قراءة/حساب (M1, M2, M3)  ->  propose_*  ->  app.db (pending)
                                                                         |
                               إنسان بالدور الصحيح يوافق  ->  executor (مرة وحدة فقط)
```

## الملفات
| ملف | شو بيعمل | مين كتبه |
|---|---|---|
| `pharmapilot_agent/tools.py` | 15 أداة: 10 قراءة/حساب + 5 اقتراحات. مخططات `strict` | Claude |
| `pharmapilot_agent/prompts.py` | تعليمات النظام (القواعد والحدود) | Claude |
| `pharmapilot_agent/loop.py` | حلقة الوكيل: حدود، تتبّع كل خطوة، تكلفة، تسجيل | Claude |
| `pharmapilot_agent/offline.py` | إعادة تشغيل تسجيل + وضع قواعد ثابتة بدون LLM | Claude |
| `pharmapilot_agent/cli.py` | أوامر الطرفية | Claude |
| `pharmapilot_agent/store.py` | `app.db`: التشغيلات، الخطوات، الاقتراحات، الأدوار، التدقيق، الملفات | Codex |
| `pharmapilot_agent/evaluate.py` | فحص ملف مختبر صف صف مقابل قاعدة المصنع | Codex |
| `jobs/run_daily.py` | الفحص اليومي 07:00 لمجلد `data/inbox` | Codex |

## الأدوات
| أداة | المشكلة | نوعها |
|---|---|---|
| `search_catalog` | الكل | قراءة: اسم -> رقم |
| `check_production_readiness` | M1 | FEFO + نقص + مسودة طلب شراء |
| `list_lab_files`, `evaluate_lab_file` | M2 | فحص ملف (قيم ناقصة، تكرار، SST، OOS، OOT) |
| `analyze_stability_trend` | M2 | ميل الخط + شهر تجاوز الحد |
| `predict_assay_ml` | M2 | توقّع ML (دليل مساند) |
| `check_hplc_run` | M2 | SST لتشغيل واحد |
| `check_formulation_change` | M3 | نطاق BOM + تجارب سابقة + حدود الشوائب |
| `get_api_dossier` | M3 | لقطة سجلات عامة موثّقة |
| `query_factory_db` | الكل | `SELECT` واحد، قراءة فقط، 50 صف |
| `propose_purchase_order` | M1 | يحتاج `procurement` |
| `propose_qa_alert` | M2 | يحتاج `qa_manager` |
| `propose_hplc_retest`, `propose_data_correction` | M2 | يحتاج `qc_supervisor` |
| `propose_formulation_review` | M3 | يحتاج `rnd_lead` |

## نقطة الموافقة (مفروضة بالكود، مش بالتعليمات)
1. ما في عند الوكيل أي أداة بتكتب على قاعدة المصنع أو بتبعث إيميل. قاعدة المصنع مفتوحة `mode=ro` + `query_only`.
2. كل `propose_*` يحفظ الاقتراح `pending`، وبيتفحص شكله (`validate_payload`): المدخلات من الـLLM تعتبر غير موثوقة.
3. `decide_action` يرفض أي دور غلط (`PermissionError`).
4. `execute_action` يحجز الإجراء بأمر ذرّي واحد: كبستين = تنفيذ واحد. `pending` أو `rejected` ما بتتنفذ أبداً.
5. طلب الشراء ينكتب حتى لو فشل الإيميل (نجاح السجل منفصل عن نجاح الإيميل).
6. الإيميلات تنحط في `outbox` (P4 يبعتها) ومسموحة بس لعناوين `@pharmapilot.local`؛ وكل إشي ينسجل في `audit_log`.
7. نفس الاقتراح المفتوح (نفس النوع والتفاصيل) ما بينحفظ مرتين.
8. حدود: تسجيل الدخول والأدوار الحقيقية مسؤولية شاشة P4؛ أوامر الطرفية للمشغّل الموثوق فقط.

## الحدود
أقصى 15 استدعاء أداة و240 ثانية لكل هدف؛ بعدها الوكيل يكتب تقريره بدون أدوات (`tool_choice: none`).
`thinking: adaptive`، `effort: medium`، تخزين مؤقت للتعليمات والأدوات (`cache_control`)، و`fallbacks: "default"` إذا رُفض الطلب.

## التكلفة
السعر: $4 لكل مليون token مدخل، $20 لكل مليون مخرج، $0.20 للمخزّن مؤقتاً.
كل تشغيل يحسب تكلفته الفعلية من `usage` وتنحفظ مع التشغيل (`runs.cost_usd`).

## التشغيل
```powershell
copy .env.example .env      # وحط ANTHROPIC_API_KEY
python -m pharmapilot_agent run "هل نقدر نصنع 200000 حبة Paracetamol 500 mg بتاريخ 2026-12-01؟"
python -m pharmapilot_agent run "افحص ملف المختبر هذا" --file 2026-11-25_hplc_lab2.csv
python -m jobs.run_daily                     # الفحص اليومي (أضف --offline بدون إنترنت)
python -m pharmapilot_agent actions --status pending
python -m pharmapilot_agent decide 4 approve --user sara --role qa_manager
python -m pharmapilot_agent execute 4
python -m pharmapilot_agent trace 2
python -m pharmapilot_agent replay data/replays/run_2.json   # بدون API
```

## المنفّذ مقابل غير المنفّذ
- منفّذ: كل ما فوق، مع 77 اختبار (منها 18 للوكيل بـ Claude وهمي، بدون تكلفة).
- غير منفّذ هنا: إرسال الإيميل الفعلي وشاشات الموافقة (P4)، ربط ERP حقيقي.
