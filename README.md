# OSCE Simulator

Voice-first OSCE practice simulator. FastAPI + SQLite backend, single-page vanilla JS frontend,
Claude (Anthropic) for roleplay/grading, ElevenLabs for STT/TTS. See
`OSCE Simulator — Technical Spec.md` for the full design.

## Getting started (your own copy, your own keys)

You run your own copy with your own API keys, so you pay only for your own use. Your progress
(attempts, spaced-repetition schedule, flags, settings) lives in your own `data/osce.db`. The
repo ships the built content: drill banks, checklists, practice cases and image cards.

### 1. Get your keys

- **Claude:** create an account at [console.anthropic.com](https://console.anthropic.com), add
  some credit under *Billing*, then create a key under *API keys*. It's used for live drill
  marking, writing drill questions, roleplay and grading. Drilling usually costs cents per
  session. The `pipeline/` build scripts cost more, but you don't need them, because the banks
  are already built.
- **ElevenLabs:** create an account at [elevenlabs.io](https://elevenlabs.io). Under
  *Developers → API keys*, create a key with speech-to-text and text-to-speech enabled. It's
  used for transcribing you as you drill out loud, and for the patient's voice in stations.
  It's optional: without it you can type your answers.

### 2. Install and run locally

You need Python 3.12+ and git. `poppler-utils` (`pdftotext`) is needed only for the build
scripts.

```bash
git clone <repo-url> osce_trainer && cd osce_trainer
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # then paste your two keys into .env
uvicorn app.main:app --host 127.0.0.1 --port 8200
```

Open **http://localhost:8200** and allow microphone access. Browsers only allow the microphone
on `localhost` or on HTTPS sites, which is why hosting it remotely needs the Tailscale HTTPS
setup below. In **Drills → ⚙ Settings**, set your exam date (spaced repetition paces itself to
it) and your daily goal.

On first use the app writes drill questions as each checklist comes up, a one-off cost of a few
cents each. Opening the drill screen also builds "station extras" from the practice cases in the
background.

`.env` is git-ignored. Never commit it, and never share your keys.

### 3. (Optional) Host it on a Vultr server, reachable only through Tailscale

This lets you drill from your phone or any laptop. The app has no login of its own, so it must
**not** be open to the internet. Tailscale puts it on a private network that only your own
devices can reach, and gives it an HTTPS address so the microphone works.

1. **Create the server.** On [vultr.com](https://www.vultr.com), go to *Deploy → Cloud Compute
   (shared CPU)*. Choose Ubuntu 24.04 and the smallest plan with 1–2 GB RAM (about US$6–12 a
   month), in a nearby region (Sydney or Melbourne). Add your SSH key, then deploy.
2. **Install the basics:**
   ```bash
   ssh root@<server-ip>
   apt update && apt install -y git python3-venv python3-pip poppler-utils
   ```
3. **Get the code onto the server.** For a private repo, the simplest way is a *deploy key*:
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/osce_deploy -N ""
   cat ~/.ssh/osce_deploy.pub
   ```
   Paste the printed key into the GitHub repo's *Settings → Deploy keys* (read-only is fine),
   then clone:
   ```bash
   GIT_SSH_COMMAND="ssh -i ~/.ssh/osce_deploy" git clone git@github.com:<owner>/<repo>.git /opt/osce_trainer
   cd /opt/osce_trainer && git config core.sshCommand "ssh -i ~/.ssh/osce_deploy"
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   cp .env.example .env && nano .env        # your keys
   ```
4. **Run it as a service** that restarts on boot and is bound to localhost only. Create
   `/etc/systemd/system/osce.service`:
   ```ini
   [Unit]
   Description=OSCE trainer
   After=network.target

   [Service]
   WorkingDirectory=/opt/osce_trainer
   ExecStart=/opt/osce_trainer/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8200
   Restart=always

   [Install]
   WantedBy=multi-user.target
   ```
   Then run `systemctl daemon-reload && systemctl enable --now osce`.
5. **Install Tailscale on the server and join your tailnet:**
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   tailscale up            # open the printed link and sign in
   ```
   In the [Tailscale admin console](https://login.tailscale.com/admin/dns), enable **MagicDNS**
   and **HTTPS Certificates**.
6. **Serve the app over HTTPS, on your tailnet only:**
   ```bash
   tailscale serve --bg --https=443 http://127.0.0.1:8200
   tailscale serve status   # shows https://<server-name>.<your-tailnet>.ts.net
   ```
7. **Install Tailscale on your phone and laptop**, sign in with the same account, and open that
   `https://…ts.net` address. Add it to your phone's home screen.
8. **Firewall.** The app only listens on localhost, so nothing else needs opening. Allow SSH and
   enable the firewall:
   ```bash
   ufw allow OpenSSH && ufw enable
   ```

**Updating:**

```bash
cd /opt/osce_trainer && git pull && .venv/bin/pip install -r requirements.txt && systemctl restart osce
```

Your `data/` and `.env` aren't touched by updates.

## Run (development)

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8200 --reload
```

Case bank lives in `cases/*.json` (schema documented in the spec) and is loaded into SQLite
(`data/osce.db`) on every startup — editing/adding a case JSON file and restarting is enough,
no migration step needed.

## Case generation pipeline (offline, run locally — not on the server)

Three steps, matching the spec's suggested order:

1. **Convert existing rubrics first** (lowest risk — already exam-calibrated):
   ```bash
   python -m pipeline.rubric_to_case pipeline/inputs/exemplars/some_rubric.pdf \
       --id resp-smoking-cessation-01 --domain respiratory --station-type history_and_counselling
   ```

2. **Real peer-group feedback sheets drive targeting automatically.** Drop scanned assessment
   sheets (PDF, filename `YYYYMMDD_Topic.pdf`) into `pipeline/inputs/feedback/`. These are
   usually handwritten/scanned — circled ratings, ticked criteria, handwritten comments — so
   `app/peer_feedback.py` sends each PDF to Claude as a native vision document (not plain text
   extraction, which would miss all of that) and stores structured results (per-domain ratings,
   global rating, specific weaknesses/strengths) in the DB. Trigger a scan from the app's
   **My Progress** screen ("🔄 Rescan feedback") or:
   ```bash
   python -c "from app.peer_feedback import scan_and_parse_new_files; print(scan_and_parse_new_files())"
   ```
   Only new files (not already in the DB) are parsed — cheap to re-run.

   `app/analytics.py` blends this with in-app session history into one recency-decayed weakness
   signal: peer feedback counts ~3x an in-app session, and both decay with a ~3-week half-life so
   recent performance dominates (tunable via `PEER_WEIGHT_MULTIPLIER`/`HALF_LIFE_DAYS` in that
   file). The My Progress screen shows the resulting timeline, weakest exam domains, and specific
   recent weaknesses — the same numbers that bias fresh generation below.

3. **Generate new cases** aligned to exemplar cases and the weakness analysis. Drop example case
   JSON files and/or reference rubric PDFs into `pipeline/inputs/exemplars/`, then:
   ```bash
   python -m pipeline.generate_cases --count 5
   python -m pipeline.generate_cases --count 3 --domain endocrine --station-type physical_exam
   python -m pipeline.generate_cases --count 5 --skip-guidance   # ignore weakness targeting
   ```
   Drafts land in `pipeline/generated_cases/`, never directly in `cases/`.

4. **Human review is non-negotiable.** Read each draft, check clinical accuracy and that every
   `detection` string is unambiguous, then promote it:
   ```bash
   python -m pipeline.import_case some-case-id.json
   ```

PDFs and generated drafts are gitignored by default (`pipeline/inputs/feedback/*.pdf`,
`pipeline/generated_cases/*.json`) since they may contain personal practice data — remove those
lines from `.gitignore` if you want them version-controlled instead.

## Layout

- `app/` — FastAPI app, WebSocket session engine, Anthropic (roleplay/grading) and ElevenLabs
  (STT/TTS) wrappers, SQLite access, peer feedback parsing (`peer_feedback.py`) and the weighted
  weakness analysis behind My Progress and generation targeting (`analytics.py`). Any saved case
  can be exported as a printable pack for practicing with peers (`export_pack.py`, via the
  "📤 Export for peer practice" button) — a door stem + tasks sheet, one blank mark sheet
  matching the real assessment sheet format (checklist tickboxes, domain ratings, global rating,
  free-text lines), and a host-only debrief overview (full checklist with detection criteria +
  an LLM-written talking-points summary).
- `cases/` — live case bank (JSON, version-controlled).
- `static/` — frontend (vanilla JS, silence-based VAD for mic turn-taking, text-input fallback).
- `pipeline/` — offline case generation tools, run locally.
- `media/` — two merged sources of clinical images/audio, both conditionally revealed by the
  roleplay model via a `{{MEDIA:<id>}}` token when a case's `media[].reveal_condition` is met
  (e.g. candidate asks to see the rash). Voice-first by design: media is matched to a case
  *after* its content is generated (see `app/media_match.py`), never the other way round — most
  cases end up with none, a case only gets one on a genuinely confident, specific match (aim
  ~30-50% of cases overall).
  - `media/manifest.json` — a small, openly-licensed set (Wikimedia Commons, CDC PHIL) with full
    source/license/attribution per item, referenced directly by id. To add more: find an
    openly-licensed item (the Wikimedia Commons search API works well), download it into
    `media/images/` or `media/audio/`, and add a manifest entry.
  - The user's personal Obsidian clinical vault (`VAULT_MEDIA_DIR` in `.env`, default
    `/opt/obsidian-vault-clinical/Media/Images/`) — thousands of well-named study images, served
    read-only straight from that directory (never copied) and indexed by filename in
    `app/vault_media.py` (excludes year-prefixed exam-screenshot files like `2021GITBTQ10.PNG`).
    Too large to put in a prompt directly, so `app/media_match.py` does keyword search + a cheap
    model call to confirm a real match, rather than the generation model picking an id itself.
    Add more images by just dropping them in that folder — no code change needed, the index
    rebuilds on next server restart.
- `data/` — SQLite DB (gitignored).

## Checklist drills

A separate recall-training mode (🧠 in the header, or the card on the home screen), built from the
Checklist Helper library in `checklists/*.json` (`app/drills.py`). Every checklist node with 2+
children becomes a drill, top-down: whole mnemonics (SIGECAPS, SMOCC), each structured approach's
outline, each section, and each sub-section (abdominal exam → Abdomen → Percussion). Each drill
opens with a short AI-written context question (cached in the DB per checklist, regenerated when
the checklist changes). You rattle off the answer by voice or by typing, and items tick off live on hidden Wordle-style
tiles. Voice is on by default and input only: nothing is spoken back. The browser streams mic
audio straight to ElevenLabs Scribe v2 Realtime (single-use token from `/api/drills/stt-token`),
biased with each drill's item terms, and falls back to batch Scribe v2 chunks if streaming can't
connect. Get every item and it holds about 3.5s so you can read the list, then auto-advances. Otherwise Done shows the AI marking, which you can flip per item. Skip
shows what you missed and counts it. Hints put letters on the tiles, then reveal items one at a
time; items named before opening the hint still count, anything named after it or revealed is a miss. While voice is on, saying "hint", "skip", "done" or "next" works
as a command. Drills from the same topic tend to follow each other, and sampling favours your
lowest recency-weighted accuracy. Topic clusters live in `DRILL_GROUPS` in `app/drills.py`; a new
checklist not listed there still gets drilled under "Other".

### Full exams run section by section

A full exam is drilled in order, one section at a time. You open a section by saying its name
("Introduction", "General inspection", "Posterior chest"…). Marking then sees only that section,
and only what you've said since opening it, so no step can tick early or from another section.
Completing every step opens the next; "Next section ⏭" (or saying "next section" / "move on")
closes it early, and the rest counts as missed. Hint reveals the next section's name. Bundled
checklist lines are split into their separate steps (the section drills' splits), and steps show
as indented sub-lists under their section, both live and on the results.

### Station extras

A second drill track (`app/station_extras.py`) built from the cases' marking checklists. Per case,
one model call keeps only the clinical content that goes beyond the personal checklist library
(condition-specific red flags, management, counselling, consent risks). It drops what the library
already covers and generic communication, and groups the rest into 2–8 item drills with their own
questions. Results are cached in the `drill_extras` table and rebuilt only when a case's checklist
changes. Nothing is ever written to `checklists/`. Extras are badged "Station extra"; the drill
screen's source selector switches between *My checklists*, *Mix* (~30% extras) and *Station
extras*. Each distilled item records the marking items it came from, so an extra built from items
missed in your last graded attempt at that station starts out weighted as weak. Builds run in the
background when the drill screen opens, practiced cases first.

### Grilling

A third drill track (`app/grilling.py`): quick-fire examiner questions, the assumed knowledge
an examiner probes after the routine ("What are the long-term complications of lithium?",
"First-line management of Ramsay Hunt?"). It's medication-heavy. Each card is one question plus
its answer points. Cards use the same voice marking with partial credit, and show a short
explanation afterwards.

- **Breakouts** (⚡ Breakouts toggle, on by default): every 3 checklist drills, 4 grilling
  questions follow. They come from the topic you were just drilling (`BREAKOUT_GROUPS` maps
  checklist topics to grilling groups) and stay in one group for the whole burst, so
  psychiatry questions follow SIGECAPS, never ECG questions. The **⚡ Grilling** source button
  serves only grilling.
- **The bank** lives in `grilling/<group>.json`: reviewable, hand-editable, and loaded on every
  request (no restart needed after editing). `pipeline/build_grilling.py` writes it offline on
  Claude Opus 5.5, from two sources:
  - your vault's ATHLETICS drug-counselling flashcards, tidied into answer points
  - `TOPIC_PLAN`, the drugs and conditions examiners grill on, grounded in your matching vault
    notes

  A second, independent call audits every card against current Australian practice (eTG, AMH,
  Immunisation Handbook) and fixes or drops it. Its notes go to `grilling/_build_log.txt`.
  ```bash
  python -m pipeline.build_grilling                       # build whatever's missing
  python -m pipeline.build_grilling --group Neurology --topic "Myasthenia gravis" --count 4
  python -m pipeline.build_grilling --group Psychiatry --rebuild
  ```
  Set `"reviewed": true` on a card you've checked: rebuilds never overwrite it, and the "not yet
  reviewed" note disappears.
- **Marking is meaning-based on grilling cards and station extras.** A clinically equivalent
  phrase credits the point ("bradycardia" for "slow escape rhythm"), and each point carries an
  `accept` list of spoken phrasings. `python -m pipeline.build_grilling --tidy` adds those lists
  to cards that lack them. Checklist sections stay strict: you have to say the step.
- **Implied, half credit (amber ½):** when what you said logically entails a point without
  stating it. The marker applies this conservatively; anything merely related is still a miss.
- **After the results come up**, a review call adds a coaching line under each missed or implied
  point, tied to your actual words (a line that misquotes you is discarded). It also gives each
  guess a verdict: correct, conditional (with when it applies), or incorrect. This is display
  only; the score doesn't change.
- **⚑ Wrong or misleading** on a grilling card retires that question (logged in `drill_flags`)
  without counting the attempt. Rewording the card's question in the JSON brings it back.

### Full exams

A fourth source (🩺 **Full exams**, `build_full_exam_units` in `app/drills.py`) drills each
physical exam checklist (`physicalexam_*`) whole, from introduction to conclusion. Each tile is
a section and each section's steps are its parts, so credit is the fraction of steps named, and
order counts. A section with more than 10 steps is split into its sub-sections, so the abdomen
becomes Inspection, Light palpation, Liver and so on. Question wording comes from
`FULL_EXAM_NAMES`. These drills are never mixed into the other sources, and breakouts are off
here. Unit ids are `full:<checklist id>`.

### 💊 Rx rapid-fire

A fifth source: one-line first-line-management prompts ("Stable narrow-complex SVT, vagal
manoeuvres failed: first-line drug?" → adenosine). The question pins every piece of context that
changes the answer (acute vs prophylaxis, stable vs unstable, child, pregnancy), so exactly one
answer is right. The marked point is the drug or intervention. The classic dose is the detail
line, which read-back has you say. The bank lives in `rapidfire/<group>.json` (same card shape
as grilling, `r:` unit ids) and is built offline by `pipeline/build_rapidfire.py` on Opus,
grounded in the past-station list.

**Source check (web-grounded).** Every card is checked by a separate call with web search
restricted to public Australian guideline sites (`SOURCE_DOMAINS`: state health departments, RCH,
ASCIA, Asthma Handbook, Heart Foundation, ANZCOR, RACGP and others). The call must cite, per
card, a page and a verbatim quote supporting the answer and dose. In code, a citation counts only
if its URL is on an allowed domain and was actually returned by that call's searches. A card with
no valid citation is dropped, and wrong answers or doses are corrected (notes in
`rapidfire/_source_log.txt`). The app serves only source-checked cards (or ones you've marked
`"reviewed": true`), and the answer screen links the confirming pages. Limits: eTG and AMH are
paywalled and can't be searched, so a card only they cover is dropped. A source check confirms
the answer against a published page, but it isn't a clinician's review.

**Dose column.** Rx cards show treatment | dose rows. Once you name a drug, its dose cell asks
"Dose?". Say the regimen to complete the card, or Skip to see the answer as an incomplete drill,
with read-back. Each dose target is extracted from the card's source-checked detail line, never
written fresh (`--doses`). The quoted words must be in the detail, and every number in the dose
must be in the quote. Surgery and procedures leave the dose column blank.
Where guidelines give equally first-line alternatives (azithromycin or doxycycline for atypical
cover), each is its own choice (`--alternatives`). The board shows the one you named, and its
dose question is marked against that drug's own regimen. Each alternative's dose is traced to the
detail line or the source-check quotes. If an alternative has no checked dose, its dose is waived
rather than marked against the usual drug. A clean answer moves on
after 1.5s.

A flag retires the card, and editing its question brings it back.

```bash
python -m pipeline.build_rapidfire                                 # groups without a bank
python -m pipeline.build_rapidfire --group Psychiatry --count 10   # add 10 more
python -m pipeline.build_rapidfire --group Surgery --rebuild       # replace unreviewed cards
python -m pipeline.build_rapidfire --source-check                  # web-check cards not yet checked
python -m pipeline.build_rapidfire --doses                         # extract dose targets (backfill)
python -m pipeline.build_rapidfire --alternatives                  # split alternatives out, with doses
```

### Rx: ATHLETICS and reverse cards

`pipeline/build_rx_extras.py` adds two list-card formats to the Rx bank, web source-checked like
the first-line cards (each point supported by public Australian sources, missing classic points
added, no verifiable citation means dropped):

- **ATHLETICS**: one card per letter (Action, Timing, How it's taken, Length, Effects,
  Tests/monitoring, Interactions, Complications/contraindications, Supplementary advice), up to 12
  points each, for the counselling drugs in `ATHLETICS_DRUGS`. Built from your vault flashcards
  where they exist, then expanded.
- **Reverse**: one per drug in the first-line bank ("Atropine: what is it used for?"), at most 6
  high-yield indications. Drug names are first normalised ("IV insulin infusion" → Insulin).

```bash
python -m pipeline.build_rx_extras --athletics --reverse        # whatever's missing
python -m pipeline.build_rx_extras --athletics --drug Lithium --rebuild
python -m pipeline.build_rx_extras --rescope      # re-file points under the letter each answers
```

Each letter has a scope and a point cap (`LETTER_SCOPE`). L (length of treatment) is only "how
long, and how soon it works", at most 3 points. Advice like "never stop suddenly" belongs to S,
and dose titration by blood tests to T (tests). `--rescope` fixes existing cards by moving or
dropping points only. The model returns references to existing points, never text, so nothing
the source check didn't see can get in.

### Scheduling: spaced repetition (`app/srs.py`)

Every source picks its next drill by Anki-style SM-2, aimed at the exam date in ⚙ Settings. Each
drill's schedule is replayed from its attempt history. A score of 0.95+ (fluent) counts as easy,
0.85+ as good, 0.6+ as hard, and below that as again. Again brings the drill back in 10 minutes.
Passes grow the interval from 1 day to 3 days, then interval × ease, capped at half the days left
before the exam. Due drills come first, most overdue first. Never-seen drills are fed in at a
daily quota (unseen ÷ days left) so all of them are seen before the exam. When nothing's due and
the quota's met, unseen drills still come before early reviews. Within each bucket, exam
relevance and topic stickiness still apply. 📈 Stats shows what's due, today's new-card pace and
what's never been seen.

### 🧭 Frameworks (staged management)

A seventh source for the complex, staged frameworks a station leans on: COPD (CAT, mMRC, GOLD 2026
ABE, COPD-X), asthma (Australian Asthma Handbook v3.0), CAP (CURB-65, SMART-COP, SA/Qld
antibiotic tiers), AF (CHA2DS2-VA), absolute CVD risk (AusCVDRisk), heart failure, PE/DVT (Wells,
PERC, D-dimer), upper GI bleed (Glasgow-Blatchford), sepsis (SA Health), anaphylaxis (ASCIA),
T2DM, kidney (KDIGO AKI, CKD and the KHA action plan) and delirium (4AT).

- **Staged cards** (`frameworks/<group>.json`, built by `pipeline/build_frameworks.py`): one
  web-grounded Opus call per framework with verified citations. Each card is components → cut-offs
  → management → traps. Version notes are in `frameworks/_frameworks.json`.
- **Worked cases** (`app/frameworks.py`): a new patient each time for CURB-65, SMART-COP,
  CHA2DS2-VA, Wells PE, Glasgow-Blatchford, GOLD ABE, KDIGO AKI, CKD staging and 4AT. A
  calculator computes the answer. Each calculator's thresholds were checked against the researched
  sources: GOLD uses the 2026 group-E change (one moderate exacerbation), and Glasgow-Blatchford
  uses the NSW ACI discharge threshold (0). The case's id carries its seed for marking, and attempts
  are recorded against the case card.
- **Door stems**: read a stem, then name the frameworks to jot.

Frameworks get a 1.5× relevance weight in spaced repetition, so they reach you early.

```bash
python -m pipeline.build_frameworks                 # build what's missing
python -m pipeline.build_frameworks --only af --rebuild
```

### 🚨 Emergencies (A–E + specific management)

An eighth source covers 24 acute emergencies. Each runs as one sequential drill with the same
section-by-section marking as a full exam. The fixed sections are:

**Call for help → (Catastrophic haemorrhage, trauma only) → Airway → Breathing → Circulation →
Disability → Exposure → Specific management → Disposition**

In the A–E sections you name what you assess *in this emergency* and what you do then. The
Specific management section holds the condition's own treatment, such as terlipressin or
octreotide, ceftriaxone and banding within 12 h for varices. Each emergency's question is a door
stem, and the answer screen shows its take-home pearls and the cited pages.

- `emergencies/<key>.json` is built by `pipeline/build_emergencies.py`. There is one web-grounded
  Opus call per emergency, using the Australian guideline domains of the Rx source check plus
  ANZCOR, ACI and others. Citations are verified against the pages the searches returned, and an
  emergency with no verifiable citation, or with a required section missing, isn't saved.
- Steps are one action each. A dose is part of the step only where a final-year student is
  expected to know it on the spot (IM adrenaline, naloxone, hydrocortisone…), and equal
  alternatives are written as "X or Y" so either earns the step.
- Unit ids are `emerg:<key>`. They get the same 1.5× relevance as frameworks, and flags are
  logged for a hand fix.

```bash
python -m pipeline.build_emergencies                 # build what's missing
python -m pipeline.build_emergencies --only dka --rebuild
```

### 🏁 Final checklists

This tab serves just the whole-list drill of each must-know mnemonic in
`drills.FINAL_CHECKLISTS`, one tile per letter, filling as you name each part. The question is a
door stem as read in the 2.5-minute reading time; you name the checklist and every part of it.

The checklists:
- **Psychiatry:** 5 S's, DIG FAST, SIGECAPS, PPLIMP, ABCAPCIJR (MSE), AAAAA (negative
  symptoms), TRAUMA.
- **Paediatric and adolescent history:** PDFBINDS, HEADSSS.
- **Women's and sexual health:** GSMOCC, 5 Ps, PALM-COEIN, triple assessment.
- **Other screens:** ABCDE (skin lesion), CAGE, 6 Ps (limb ischaemia).
- **History and communication:** AMPLE, ATHLETICS, SPIKES, BRAN.
- **Emergencies:** 4 Hs & 4 Ts, and the A→E station.

The A→E station (`checklists/ae_station.json`) is what you *do* under each letter in every A–E
station, taken from the OSCEsense A–E checklist with the case-specific findings and treatment
removed. Each letter is a tile whose steps fill it (`CHILDREN_AS_PARTS`).

Mnemonics of repeated letters are named by count: "five Ps", "the 5 S's", "six Ps"
(`acronym_correct`). Triple assessment, 4 Hs & 4 Ts and A→E have no letter acronym to name.

### 👶 Paediatrics and 🤰 Women's health

These two tabs gather every card about their population, whatever its style: checklist mnemonics
(PDFBINDS, HEADSSS, SMOCC), the pelvic exam, grilling, Rx, antibiotics, Conditions, emergencies
(croup, PPH, eclampsia), frameworks and station extras. A card belongs if its topic group is the
tab's, or its question says so: a child's age, pregnancy, a gynae condition, or a classic
paediatric condition (`app/topic_tabs.py`). Negated mentions such as "non-pregnant adult" and
"adults & adolescents" don't count. Cards aren't copied. It's the same card, with one id, history
and spaced-repetition schedule, shown in its own tab and here, so doing it in either tab counts
for both.

**🖼️ Image cards** (`image_cards/<tab>.json` + `drill_images/`, built by
`pipeline/build_image_cards.py`). Each card has a short stem with the image under it, then asks
for the most likely diagnosis, what to exclude, the key investigation and first-line management.
The targets cover:
- **Paediatric rashes:** Kawasaki, measles, varicella, HFMD, slapped cheek, scarlet fever,
  impetigo, meningococcal purpura, HSP, eczema, eczema herpeticum, molluscum, nappy candida,
  tinea capitis and others.
- **Paediatric imaging:** steeple sign, intussusception target sign, pyloric stenosis,
  supracondylar fracture, SUFE, Perthes, boot-shaped heart, coin, rickets, NEC.
- **Women's health:** ectopic pregnancy, praevia, molar pregnancy, PCOS, fibroids, dermoid,
  mammogram, ectropion, strawberry cervix, clue cells, chancre, peau d'orange, Paget's of the
  nipple, mastitis and others.

How each card is built:
1. Candidates come from your vault notes' embedded images, `media/manifest.json` and openly
   licensed Wikimedia Commons search results (throttled downloads).
2. One Opus vision call per target checks each candidate shows the finding and has **no text at
   all** (labels, lettered arrows, scanner overlays, watermarks). It picks the best one, cropping
   off edge text if needed, and writes the card from what that image shows.
3. A second, independent vision pass re-checks every chosen image for text and drops any that
   has it.

Images are saved under a content hash, so neither the URL nor the file name names the
condition. The credit (Commons titles often name it) is shown only on the answer screen. Image
cards can be edited with ✏️ like other bank cards. Their flags are logged for a hand fix.

```bash
python -m pipeline.build_image_cards                       # targets not built yet
python -m pipeline.build_image_cards --only kawasaki --rebuild
```

### 🦠 Antibiotics (scenario-based, Australian guidance)

Every antibiotic card is in this tab. A card names the patient, the infection and the context that
decides the antibiotic (severity, allergy, pregnancy, age, setting). You name the drug or drugs,
then each one's dose, like Rx rapid-fire.

- **Scenario bank** (`antibiotics/<group>.json`, built by `pipeline/build_antibiotics.py`): 81
  scenarios. Pneumonia gets the most:
  - CAP by severity, with and without penicillin allergy
  - Tropical/melioidosis, post-influenza *S. aureus*/MRSA, Legionella
  - Aspiration, hospital-acquired (non-severe and severe or MDR-risk)
  - Pregnancy, children, COPD, bronchiectasis and pertussis

  The rest are UTI, skin and bone, abdominal, STI and obstetric, sepsis/CNS/endocarditis, and ENT.
  The pipeline is the Rx one: Opus drafts the cards following eTG, then `source_check` confirms
  or corrects each card against public Australian guidance with web search, and cards without a
  verifiable citation are dropped. The dose and alternatives passes run last. eTG and AMH are
  paywalled, so the check sees only public sources that follow them (state antimicrobial
  guidelines, RCH, RACGP/AFP, Australian Prescriber).
- **Existing cards**: `app/antibiotics.is_abx_unit` finds every Rx, grilling and Conditions
  management card whose answer is an antibiotic choice (about 85), including reverse cards like
  "ceftriaxone: what is it used for?". Rx and grilling ones are left out of their own tabs and
  breakouts. A Conditions management card also stays in its condition's set of four.
- **✏️ Edit this card** (answer screen; any Rx, antibiotic, grilling or Conditions card): change
  the question, drugs, doses, equal alternatives and their doses, synonyms and the explanation,
  to match what you study from (`GET`/`PUT /api/drills/card`). The edit is written into the card's
  bank file and marked `reviewed` + `user_edited`, so rebuilds, lesson passes and source checks
  never overwrite it. The card keeps its id, history and schedule. Its answer screen shows
  "✏️ Your edit".

```bash
python -m pipeline.build_antibiotics                    # build what's missing
python -m pipeline.build_antibiotics --only pneumonia --rebuild   # your edits are kept
```

### 📝 History mnemonics

A tenth source serves only the history-taking mnemonics: the ordinary checklist drills, filtered
to `drills.HISTORY_MNEMONICS`. Each mnemonic's main drill sets a short clinical context and asks
which mnemonic you'd use and what each letter stands for (`MNEMONIC_ROOT_STYLE`). The context
must not describe any of the mnemonic's items, so it can't give letters away.

The mnemonics:
- **Paediatric history:** PDFBINDS (BINDS with Past history, Drugs and Family history added in front).
- **Psychiatry:** SIGECAPS, DIG FAST (your vault's wording), TRAUMA (PTSD), WWARTS (GAD),
  SCOFF, SSSSS, CAGE and PLIMPP (suicide risk).
- **Other histories:** HEADSSS, SMOCC, WWQQAAB, AMPLE, SPLATT (falls), MJ THREADS (past medical
  history), SNOOP (headache red flags), TUNA FISH (back pain red flags), the 5 Ps (sexual
  history) and the systems review.

The new mnemonics are files in `checklists/`. Their bracketed examples are reminders, not
required parts (`PARTS_OVERRIDES`).

### 📚 Conditions (symptoms, differentials, investigations, management)

A ninth source covers every condition on the MD2 EOY progression tracker
(`pipeline/inputs/exemplars/MD2 EOY Clinical Skills Exam - Progression Tracker.pdf`, 165 rows).
Each condition has four cards, and a card-type picker next to the topic selector drills one kind
at a time:

| Card | Question | Answer |
|---|---|---|
| Symptoms & signs (`presentation`) | "<Condition>: high-yield symptoms and signs?" | Most discriminating first |
| Differentials (`ddx`) | A symptom-led stem that **doesn't name** the condition | The condition itself first, then the top differentials; each one's detail is the feature that separates it |
| Investigations (`ix`) | "…which investigations, and which is diagnostic?" | The diagnostic test first (detail starts "Diagnostic:") |
| First-line management (`mx`) | "<Condition>: first-line management?" | The drug in the point, with dose, route and duration in the detail |

- `conditions/<group>.json` is built by `pipeline/build_conditions.py`, which parses the tracker
  PDF with `pdftotext`. There is one web-grounded Opus call per condition, using the Rx source
  check's Australian guideline sites. Earlier flag lessons (`bank:all`) go into the prompt.
  Citations are verified against the pages the searches returned, and a condition without one
  isn't saved.
- The tracker's exam column maps onto the existing topic groups. Gynae rows go to Women's
  health, and the endocrine rows listed under "MSK (General Screen)" go to Abdominal & endocrine.
- Unit ids are `c:<condition>--<format>`. These are bank cards marked for meaning, and flags get
  the same web-grounded repair as the Rx and grilling cards. A differentials card shows
  "Differential diagnosis" above the question rather than the condition's name.

```bash
python -m pipeline.build_conditions                 # build what's missing
python -m pipeline.build_conditions --only "Gout" --rebuild
python -m pipeline.build_conditions --list          # the parsed tracker
```

### Read-back

When a drill isn't a clean sweep, Next stays locked on the answer screen until you've read the
answers out loud. Every line is required (or only your misses: ⚙ Settings → Read-back), including
section headings, each part, and the technique line under an item. Nested sub-steps,
explanations and coaching notes are optional. Lines are matched in the browser against the live
transcript, with no model call: a line counts once ~70% of its key words are heard close
together, allowing for STT slips. Reading the last line moves on by itself. Each required line has a small
checkbox for ticking it by hand when STT won't catch a term ("Pemberton's sign"). A hand untick
sticks, and isn't re-ticked from the transcript. It isn't enforced while voice is off, and "skip
read-back" is the escape hatch if transcription misbehaves.

### Daily goal, trend and search

- **Daily goal:** a bar under the drill header shows today's recorded drills (local midnight
  reset) against a goal set in ⚙ Settings (default 100, stored in the `app_settings` table).
- **📈 Stats → Score per drill over time:** every attempt as a dot, with a trailing moving
  average (5/10/20/50) through them. It can be filtered by source, and it follows the topic
  selector.
- **🔍 Search:** free text over every drill's title, questions and full answer key. Every word
  must match. Tap a result to see its answer, then "Drill this →" to do that exact drill.

### ⚑ Flags: a human-in-the-loop fix for questions (`app/drill_feedback.py`)

Flag any drill from its results screen. Pick a reason (gave the answer away, unclear or pointed
at the wrong thing, unrealistic or unsafe scenario, answer key wrong, marking wrong, other) and
optionally add a comment, typed or spoken ("send" to submit). The attempt isn't counted. The
flag sends the question, your full answer, how each item was marked and your guesses, and a
background repair then:

- **Checklist drills:** diagnoses the question and writes a replacement, which goes into
  rotation only if the independent checker passes it. If your reason was about the question
  itself, it never goes back in, whatever the model thinks.
- **Grilling cards:** Opus revises the card (question, answer points, accepted phrasings such as
  EUC = U&E), retires it, or keeps it if it was fairly marked.
- **Every flag teaches a rule.** The rule is saved in `drill_lessons`, either for that checklist,
  for all checklists, or for that grilling group. All later question writing and checking
  follows it, and so does `pipeline/build_grilling.py`. The rest of the same checklist is
  re-checked against just the new rule (a breach must quote its offending words), so one flag
  can't churn the library.

📈 Stats → "Your flags" shows each flag, what was done and the rule it produced.


## Status vs. build plan

Steps 1-6 of the spec's build plan are implemented (voice loop, timers, grading, SQLite, case
bank with 2 seed cases, generation pipeline). Step 7 (deploy to Vultr) is not done — deploy the
same way as the other FastAPI/SQLite apps on that box (reverse proxy for TLS + WebSocket
upgrade headers, systemd unit running uvicorn, `.env` populated on the box).
