# Exam Alert System (2027)

Automatically checks official exam websites every **6 hours** using GitHub Actions (free, zero AI/LLM calls), sends **Telegram alerts**, and shows a **mobile-friendly dashboard** on GitHub Pages.

## Exams Tracked (Official Pages Only)
1. **BITSAT 2027** — https://admissions.bits-pilani.ac.in/ (+ `/FD/FD.html`)
2. **JEE Main 2027 Session 2** — https://jeemain.nta.nic.in/
3. **MHT CET 2027 PCM (Both Attempts)** — https://cetcell.mahacet.org/ *(filters out PCB-only notices)*
4. **RUBEE 2027 (Ramdeobaba University, Nagpur)** — https://rbunagpur.in/ *(also probes `admissions.rbunagpur.in`)*
5. **Scaler SST NSET (2027 Batch - All Rounds)** — https://www.scaler.com/school-of-technology/admission/

---

## Beginner Setup Guide (Do These 5 Steps)

### Step 1: Create a Telegram Bot & Get Your Chat ID
1. Open Telegram, search for **`@BotFather`** (verified blue tick), and press **Start**.
2. Send: `/newbot`
3. Give it a name (e.g., `My Exam Alerts`) and a username ending in `bot` (e.g., `geetesh_exam_alert_bot`).
4. Copy the **HTTP API token** BotFather gives you. This is your `TELEGRAM_BOT_TOKEN`. *(Never paste this into code!)*
5. Open your new bot in Telegram and send it any message like `hi`.
6. To get your `TELEGRAM_CHAT_ID`, open this URL in your browser (replace `YOUR_TOKEN` with your bot token):
   `https://api.telegram.org/botYOUR_TOKEN/getUpdates`
   Find `"chat":{"id": 123456789` — that number is your `TELEGRAM_CHAT_ID`.

### Step 2: Create a Free GitHub Repository & Upload These Files
1. Go to https://github.com/ and sign in (or create a free account).
2. Click **`+` → New repository**.
3. Name it `exam-alert`. Keep it **Public** (unlimited free GitHub Actions minutes and free GitHub Pages). *(Or Private if you prefer—free tier still gives 2,000 min/month.)*
4. Click **Create repository**.
5. Upload all files & folders from this project folder into your repository (keeping the `.github/workflows/check_exams.yml`, `docs/`, and `tests/` folders intact).
   - **Important:** GitHub's drag-and-drop uploader sometimes hides/skips the `.github` folder! After uploading, check that `.github/workflows/check_exams.yml` appears in your repo on GitHub. (If it's missing, click **Add file → Create new file**, name it `.github/workflows/check_exams.yml`, and paste the file's contents—or push with Git from your PC.)

### Step 3: Save Your Telegram Tokens in GitHub Secrets
1. In your GitHub repo, click **Settings → Secrets and variables → Actions**.
2. Click **New repository secret**:
   - Name: `TELEGRAM_BOT_TOKEN`
   - Secret: paste your token from BotFather
   - Click **Add secret**
3. Click **New repository secret** again:
   - Name: `TELEGRAM_CHAT_ID`
   - Secret: paste your chat ID number
   - Click **Add secret**

### Step 4: Turn On Your Mobile Dashboard (GitHub Pages)
1. In your GitHub repo, click **Settings → Pages**.
2. Under **Build and deployment → Source**, choose **Deploy from a branch**.
3. Under **Branch**, pick `main` and folder **`/docs`**, then click **Save**.
4. After ~1–2 minutes, GitHub shows your live mobile-friendly URL:
   `https://<your-username>.github.io/exam-alert/`

### Step 5: Run the Test Alert & First Real Check
1. Click the **Actions** tab in your repo.
2. Click **Exam Alert Checker** on the left.
3. Click **Run workflow** on the right.
4. Tick **"Send a fake-page TEST alert to Telegram"**.
5. Click the green **Run workflow** button.
6. Within ~1–2 minutes:
   - GitHub runs all unit tests (including `tests/fake_open_page.html`).
   - You receive a **TEST ALERT** on Telegram.
   - GitHub checks all 5 official exam websites, sends any live alerts (like Scaler NSET January Intake if open), and updates your dashboard!

From then on, it runs **automatically every 6 hours** with zero effort.
