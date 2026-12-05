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

## العقل: 3 خيارات، نفس الأدوات ونفس القواعد
| `brain` | كيف | يحتاج | متى |
|---|---|---|---|
| `claude_code` (الافتراضي) | `claude -p` + خادم MCP فيه أدواتنا الـ15 | Claude Code مثبّت ومسجّل دخول (اشتراك، بدون مفتاح API) | العرض والتشغيل العادي |
| `api` | حلقة Anthropic SDK (`loop.py`) | `ANTHROPIC_API_KEY` بملف `.env` (مدفوع) | إذا صار عندنا مفتاح |
| `offline` | قواعد ثابتة بدون LLM | ولا إشي | بدون إنترنت / خطة احتياط |

الاختيار: `run_goal(..., brain="...")` أو `--brain` بالأوامر أو `PHARMAPILOT_BRAIN` بالـ`.env`.

**أمان `claude -p`** (`claude_runner.py`):
- `--strict-mcp-config` + `--tools ""`: ما في shell ولا ملفات ولا ويب ولا أي خادم MCP غير تبعنا.
- `--allowedTools mcp__pharmapilot` + `--permission-mode dontAsk`: بس أدواتنا، بدون أسئلة.
- بيشتغل بمجلد مؤقت فاضي، و`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` و`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` و`--setting-sources project`: إعدادات وتعليمات صاحب الجهاز الشخصية ما بتدخل على الوكيل.
- `ANTHROPIC_API_KEY` بينشال من البيئة: ما في فاتورة API بالغلط.
- خادم MCP (`mcp_server.py`) بيسجّل كل أداة كخطوة بنفس التشغيل، والتشغيل بينسكّر دايماً (`done`/`stopped`/`failed`)، حتى لو انتهى الوقت.

## الملفات
| ملف | شو بيعمل | مين كتبه |
|---|---|---|
| `pharmapilot_agent/tools.py` | 15 أداة: 10 قراءة/حساب + 5 اقتراحات. مخططات `strict` | Claude |
| `pharmapilot_agent/prompts.py` | تعليمات النظام (القواعد والحدود) | Claude |
| `pharmapilot_agent/loop.py` | حلقة الوكيل: حدود، تتبّع كل خطوة، تكلفة، تسجيل | Claude |
| `pharmapilot_agent/offline.py` | إعادة تشغيل تسجيل + وضع قواعد ثابتة بدون LLM | Claude |
| `pharmapilot_agent/mcp_server.py` | نفس الأدوات الـ15 كخادم MCP (لـ Claude Code) | Claude |
| `pharmapilot_agent/claude_runner.py` | يشغّل `claude -p` بأمان ويسجّل النتيجة | Claude |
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
- `claude_code`: ما في فاتورة لكل تشغيل (من الاشتراك). بنحفظ مع التشغيل **التكلفة المكافئة** لو كان API: هدف الإنتاج ≈ $0.24، فحص ملف مختبر ≈ $0.02 إلى $0.18.
- `api`: $4 لكل مليون token مدخل، $20 لكل مليون مخرج، $0.20 للمخزّن مؤقتاً. التكلفة الفعلية تنحفظ بـ `runs.cost_usd`.

## التشغيل
```powershell
claude --version            # Claude Code لازم يكون مثبّت ومسجّل دخول
python -m pharmapilot_agent run "هل نقدر نصنع 200000 حبة Paracetamol 500 mg بتاريخ 2026-12-01؟"
python -m pharmapilot_agent run "افحص ملف المختبر هذا" --file 2026-11-25_hplc_lab2.csv
python -m jobs.run_daily                     # الفحص اليومي (أو --brain offline بدون إنترنت)
python -m pharmapilot_agent run "..." --brain api   # إذا في مفتاح API
python -m pharmapilot_agent actions --status pending
python -m pharmapilot_agent decide 4 approve --user sara --role qa_manager
python -m pharmapilot_agent execute 4
python -m pharmapilot_agent trace 2
python -m pharmapilot_agent replay data/replays/run_2.json   # بدون API
```

## المنفّذ مقابل غير المنفّذ
- منفّذ: كل ما فوق، مع 88 اختبار (للوكيل وخادم MCP ومشغّل Claude Code ببرنامج وهمي، بدون تكلفة).
- تجربة حقيقية بـ Claude Code: الفحص اليومي طلّع نفس الاقتراحات الـ6 تبعت القواعد الثابتة، والملف النظيف ما طلّع ولا اقتراح.
- غير منفّذ هنا: إرسال الإيميل الفعلي وشاشات الموافقة (P4، شوف `docs/P4_GUIDE.md` و `docs/P4_INTERFACE.md`)، ربط ERP حقيقي.
