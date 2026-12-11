# NexClaim – Insurance Claim Pre-Assessment Agent

> A production-grade AI-powered insurance claim pre-assessment SaaS platform with role-based access control, OCR document processing, real Gmail SMTP notifications, and an enterprise glassmorphism UI.

---

## 🚀 Quick Start

### 1. Clone & Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure Environment

```bash
cp .env.example .env
```

Edit `.env` and fill in:

```env
# Required: Gmail SMTP (use an App Password from myaccount.google.com/apppasswords)
SMTP_USER=yourname@gmail.com
SMTP_PASSWORD=your_16_char_app_password
FROM_EMAIL=yourname@gmail.com

# Required: Change in production
SECRET_KEY=your-super-secret-jwt-key-min-32-chars-long
```

### 3. Run the Application

```bash
uvicorn app.main:app --reload
```

The application will be available at **http://localhost:8000**

---

## 🌐 Application URLs

| URL | Description |
|-----|-------------|
| `http://localhost:8000/` | Public Landing Page |
| `http://localhost:8000/policyholder` | Policyholder Dashboard |
| `http://localhost:8000/reviewer` | Reviewer Dashboard |
| `http://localhost:8000/admin` | Admin Console |
| `http://localhost:8000/api/docs` | Interactive API Documentation (Swagger) |
| `http://localhost:8000/api/redoc` | ReDoc API Documentation |

---

## 🔑 Default Credentials

These seed accounts are created automatically on first run:

| Role | Email | Password |
|------|-------|----------|
| Admin | admin@nexclaim.com | Admin@NexClaim2024 |
| Reviewer | reviewer@nexclaim.com | Reviewer@NexClaim2024 |

> ⚠️ Change these credentials immediately in production via the `.env` file.

---

## 📁 Project Structure

```
INSURANCE_CLAIM_PRE_ASSESSMENT_AGENT/
├── app/
│   ├── shared/
│   │   ├── backend/
│   │   │   ├── config.py           # Environment configuration
│   │   │   ├── database.py         # SQLAlchemy setup
│   │   │   ├── models.py           # 19 ORM tables
│   │   │   ├── schemas.py          # Pydantic schemas
│   │   │   ├── security.py         # JWT, bcrypt, RBAC
│   │   │   ├── email_service.py    # Gmail SMTP service
│   │   │   ├── otp_service.py      # OTP lifecycle
│   │   │   ├── notification_service.py
│   │   │   └── router.py           # Auth API endpoints
│   │   └── frontend/
│   │       └── index.html          # Public landing page
│   │
│   ├── policyholder/
│   │   ├── backend/router.py       # Claim submission + AI pipeline
│   │   └── frontend/dashboard.html # Policyholder SPA
│   │
│   ├── reviewer/
│   │   ├── backend/router.py       # Claim review + decisions
│   │   └── frontend/dashboard.html # Reviewer SPA
│   │
│   ├── admin/
│   │   ├── backend/router.py       # Full admin management
│   │   └── frontend/dashboard.html # Admin SPA
│   │
│   ├── ai/
│   │   ├── ocr/ocr.py              # Tesseract + pdf2image + pypdf fallback
│   │   ├── extraction/extraction.py # Regex field extraction
│   │   ├── policy_validation/       # DB-based validation (no re-OCR)
│   │   ├── risk_scoring/            # Logistic regression classifier
│   │   ├── recommendation_engine/   # Hybrid rules + risk engine
│   │   ├── explainability/          # Natural language explanations
│   │   ├── confidence_scoring/      # Weighted confidence calculator
│   │   └── pre_assessment_brief/    # Reviewer-ready brief generator
│   │
│   ├── uploads/
│   │   ├── claims/                  # Claim documents
│   │   ├── medical_documents/       # Medical reports
│   │   └── policy_repository/       # Policy PDFs
│   │
│   └── main.py                      # App entry point
│
├── tests/
│   ├── conftest.py                  # Shared fixtures
│   ├── test_auth.py                 # Auth tests
│   ├── test_ai_modules.py           # AI pipeline tests
│   ├── test_admin.py                # Admin API tests
│   ├── test_reviewer.py             # Reviewer API tests
│   └── test_policyholder.py         # Policyholder API tests
│
├── .env.example                     # Environment template
├── requirements.txt                 # Python dependencies
├── README.md                        # This file
└── database.db                      # SQLite database (auto-created)
```

---

## 🤖 AI Processing Pipeline

### Policy Document Upload (Admin)

```
Admin uploads PDF/Image
  → OCR (Tesseract/pdf2image → pypdf fallback)
  → Field extraction (policy number, coverage limit, diseases, waiting period)
  → All data stored in `policies` table
  → No re-OCR ever needed for claim validation
```

### Claim Submission (Policyholder)

```
Policyholder uploads claim documents
  → OCR on each document
  → Field extraction (patient name, diagnosis, dates, amounts)
  → Policy lookup in DB (pre-stored → instant)
  → Policy validation (5 business rule checks)
  → Risk scoring (logistic regression: LOW/MEDIUM/HIGH)
  → Recommendation engine (APPROVE / REJECT / ESCALATE)
  → Confidence scoring (0–100%)
  → Pre-assessment brief generated
  → Reviewer + Policyholder notified via email
```

---

## 📧 Email Configuration (Gmail SMTP)

1. Go to [Google Account Security](https://myaccount.google.com/security)
2. Enable **2-Step Verification**
3. Go to **App Passwords** → Generate a 16-character App Password
4. Set in `.env`:
   ```
   SMTP_USER=yourname@gmail.com
   SMTP_PASSWORD=xxxx xxxx xxxx xxxx  (16 chars, spaces optional)
   ```

> If SMTP is not configured, the app runs in **dev mode**: OTP codes are printed to the console instead of emailed.

---

## 🧪 Running Tests

```bash
pytest --cov=app tests/ --cov-report=html
```

Target: **≥90% line coverage**, **≥85% branch coverage**

---

## 🔒 Security Features

| Feature | Implementation |
|---------|----------------|
| Password hashing | `passlib[bcrypt]` |
| JWT authentication | `python-jose[cryptography]` |
| OTP verification | 6-digit, 10-min expiry, bcrypt-hashed |
| Math CAPTCHA | Server-generated, client-validated |
| Role-based access | FastAPI `Depends` + JWT role claim |
| File validation | MIME type + extension + 10MB size check |
| SQL injection protection | SQLAlchemy ORM exclusively |
| Input validation | Pydantic strict validators |
| User blocking | `blocked_users` table checked on login |

---

## 🗄️ Database Schema (19 Tables)

`users` · `roles` · `policyholders` · `reviewers` · `admins` · `policies` · `claims` · `claim_documents` · `ocr_results` · `extracted_fields` · `validation_results` · `risk_scores` · `recommendations` · `reviewer_decisions` · `admin_decisions` · `notifications` · `audit_logs` · `blocked_users` · `escalated_claims`

---

## 📦 Tech Stack

| Layer | Technology |
|-------|-----------|
| API | FastAPI 0.110 |
| ORM | SQLAlchemy 2.0 + Alembic-ready |
| Database | SQLite (production-replaceable with PostgreSQL) |
| Auth | JWT (python-jose) + bcrypt (passlib) |
| OCR | Tesseract + pdf2image + pypdf (fallback) |
| Email | Python smtplib + Gmail SMTP SSL |
| Testing | pytest + pytest-cov + FastAPI TestClient |
| Frontend | HTML5 + CSS3 + Vanilla JS (ES6+) |

---

## 🏥 Roles

| Role | Access | Account Creation |
|------|--------|-----------------|
| **Policyholder** | Submit claims, track status, view AI results | Self-registration + email OTP |
| **Reviewer** | Review claims, approve/reject/escalate | Admin only |
| **Admin** | Full system management, policy CRUD, user management | Seeded via `.env` |

---

## 🔧 OCR Setup (Optional but Recommended)

For best OCR quality, install system dependencies:

**Windows:**
1. Download [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki)
2. Add Tesseract to PATH
3. Download [Poppler for Windows](https://github.com/oschwartz10612/poppler-windows/releases)
4. Add `poppler/bin` to PATH

**Without Tesseract**: The system falls back to `pypdf` for PDFs (good quality for text-based PDFs) and logs a warning for images.

---

© 2024 NexClaim. All rights reserved.
