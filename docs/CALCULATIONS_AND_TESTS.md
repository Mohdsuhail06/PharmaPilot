# PharmaPilot – Calculations & Tests Documentation

## 1. Overview

This document describes the implementation and testing of the Calculations & Tests components developed for the PharmaPilot project.

The work covers three main modules:

- **M1 – Production Calculations:** Material requirement calculations, FEFO lot allocation, shortage detection, and purchase order drafting.
- **M2 – Stability & Quality Control:** HPLC System Suitability Test (SST) validation, stability result classification, trend analysis, and machine learning predictions.
- **M3 – Formulation Evidence:** Evaluation of proposed formulation percentages against approved formulation ranges and available supporting evidence.

---

## 2. M1 – Production Calculations

### 2.1 Material Requirement Calculation

The system calculates the required quantity of each raw material based on:

- Product ID.
- Planned production quantity.
- Bill of Materials (BOM).
- Material unit and quantity per unit.

The calculation supports unit conversion where required, including milligrams, grams, and kilograms.

**Function:** `calculate_material_requirements()`

### 2.2 FEFO Lot Allocation

The system allocates available raw material lots using the FEFO principle (First Expiry, First Out).

Eligible lots are selected based on their release status, available quantity, unit compatibility, and expiry date relative to the planned production date.

The function returns:

- Required quantity.
- Allocated quantity.
- Remaining shortage.
- Selected lot allocations.
- Excluded lots.

**Function:** `allocate_materials_fefo()`

### 2.3 Shortage Detection and Purchase Order Draft

When available inventory is insufficient, the system calculates the shortage and prepares a purchase order draft.

The suggested order quantity considers the material's minimum order quantity.

A supplier suggestion is generated using available supplier records and their historical performance information.

The purchase order remains a draft and is not automatically submitted.

**Function:** `create_purchase_order_draft()`

---

## 3. M2 – Stability & Quality Control

### 3.1 HPLC System Suitability Test (SST)

The system validates HPLC runs against the configured acceptance criteria:

| Parameter | Acceptance Criteria |
|---|---|
| RSD | ≤ 2% |
| Theoretical Plates | ≥ 1300 |
| Related Substances Plates | ≥ 2000 |
| Asymmetry | ≤ 2 |

The function returns PASS or FAIL and identifies the failed criteria.

**Function:** `validate_hplc_sst()`

### 3.2 Stability Result Classification

Stability results are classified into:

- **PASS:** Result is within specification and does not meet the configured OOT rule.
- **OOT:** Assay decreases by at least 4 percentage points from its baseline while remaining within specification.
- **OOS:** Result is outside the approved specification limits.

**Function:** `classify_stability_result()`

### 3.3 Traditional Stability Trend Analysis

A linear trend analysis is used to evaluate stability measurements over time.

The analysis calculates the slope and estimates the next value using the observed trend.

It also checks whether the estimated value exceeds the specification limits.

**Functions:**
- `analyze_stability_trend()`
- `analyze_study_trend()`

### 3.4 Machine Learning Stability Prediction

A machine learning module was added to compare multiple prediction models.

The evaluated models include:

- Linear Regression.
- Extra Trees.
- Random Forest.
- Gradient Boosting.
- Persistence Baseline.

The models are compared using:

- MAE (Mean Absolute Error).
- RMSE (Root Mean Squared Error).
- R² Score.

**Best-performing model in the recorded evaluation:** Linear Regression.

| Model | MAE | RMSE | R² |
|---|---:|---:|---:|
| Linear Regression | 0.006923 | 0.01227 | 0.999876 |
| Extra Trees | 0.010490 | 0.02269 | 0.999576 |
| Random Forest | 0.018732 | 0.04622 | 0.998241 |
| Gradient Boosting | 0.038281 | 0.07968 | 0.994770 |
| Persistence Baseline | 0.592113 | 0.681995 | 0.616932 |

**Important:** These metrics describe the available synthetic dataset evaluation. They do not establish that the model will achieve the same accuracy on real pharmaceutical stability data.

### 3.5 Prediction Example – Study 104

The machine learning model was tested on Study 104 (Melatonin).

| Field | Value |
|---|---:|
| Last recorded timepoint | 36 months |
| Last recorded assay | 90.212 |
| Predicted next timepoint | 39 months |
| Predicted assay | 87.094 |
| Minimum specification | 92 |
| Maximum specification | 108 |
| Predicted status | OOS |

The prediction indicates a value below the minimum specification limit.

The prediction is intended as an early warning and does not replace laboratory testing or formal Quality Control review.

---

## 4. M3 – Formulation Evidence

The formulation evidence module evaluates a proposed material percentage against available supporting information.

The evaluation considers:

1. Approved BOM formulation range.
2. Historical formulation trials.
3. Available impurity reference limits.

The output includes:

- Product ID and material ID.
- Material name.
- Nominal percentage.
- Proposed percentage.
- Percentage deviation.
- Approved minimum and maximum percentages.
- Evidence-related information and supporting records.

**Function:** `analyze_formulation_evidence()`

**Important:** This module provides evidence screening and comparison. It does not independently approve a formulation change or establish regulatory acceptance.

---

## 5. Testing and Validation

Automated tests were implemented using `pytest`.

The final recorded test execution completed successfully:

**41 tests passed.**

The tests cover:

- Production material calculations.
- FEFO allocation and shortage detection.
- Purchase order draft generation.
- HPLC SST validation.
- Stability result classification.
- Stability trend calculations.
- Machine learning and stability integration.
- Formulation evidence evaluation.
- Invalid input handling and error cases.

The successful test run confirms that the tested project functions passed their current automated test cases.

---

## 6. Technologies and Libraries

- Python
- SQLite
- scikit-learn
- NumPy
- pandas
- pytest

---

## 7. Limitations and Considerations

- The project uses synthetic pharmaceutical data.
- Supplier recommendations are based on available historical supplier records and do not confirm current supplier availability.
- Stability predictions are estimates and require laboratory confirmation.
- Formulation evidence screening does not replace qualified scientific, Quality Control, or regulatory approval.
- Machine learning evaluation results should not be treated as proof of real-world pharmaceutical performance.

---

## 8. Conclusion

The Calculations & Tests work provides three complementary capabilities within PharmaPilot:

- M1 supports production planning and raw material availability decisions.
- M2 supports analytical quality checks and stability monitoring.
- M3 supports formulation evidence comparison.

Together, these modules provide calculation, validation, prediction, and evidence-screening capabilities that support the wider PharmaPilot workflow.

---

## 9. Review updates

Changes made after the code review of PR #1 (agreed with the author):

- **Pinned library versions** in `requirements.txt` (`scikit-learn==1.9.1`, `numpy==2.5.5`, `pandas==3.1.2`) so a clean install gives the same results on the demo laptop.
- **`validate_hplc_sst(db, None)`** now returns status `UNKNOWN` instead of raising an error. 7,770 stability results (water, hardness, content uniformity) have no HPLC run, and lab files can miss the link. An ID that does not exist still raises `ValueError`.
- **`analyze_study_trend(..., up_to_month=None)`**: a cutoff so the agent only sees pulls it would already have. Study 104 with `up_to_month=18` uses months 0-18 (slope -0.29 %/month, next value 93.692 %).
- **`projected_cross_month`** in every trend result: the month where the fitted line meets the limit it is heading to (needs at least 3 points; `None` for a flat trend or if the limit was already crossed). Study 104 at month 18: about month 29.8.
- **`analyze_formulation_evidence`** uses its own cursor and no longer changes the caller's `db.row_factory`.
- **New tests** (8): unknown SST, trend cutoff, projected crossing (3 cases), a released-but-expired lot is never allocated (LOT-01036), a lot expiring on the production day is excluded, and the connection's row factory is untouched. Total: 49 tests, all passing.
