# Website Project (`eliburgessconsulting.com`) — Architecture & Orchestrator Guide

> **Multi-Agent & Homelab Sync Rule:**  
> Always inspect `git status` before overwriting files, keep prose centralized in [`src/data/site-content.ts`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/src/data/site-content.ts), and run `bash scripts/sync-homelab.sh` after committing so Forgejo (`CT 107`), GitHub/Cloudflare (`origin`), `VM 102` live preview, `CT 106` SMB share, and `CT 104` FastAPI stay synchronized.

---

## 1. Hybrid Edge + Homelab Topology

| Component | Host / Location | Address / URL | Details |
| :--- | :--- | :--- | :--- |
| **Fedora Workstation** | `pc.internal` (`192.168.0.117`) | `/home/elib_fedora/Antigravity/Dashmanager/Website` | Node v24, direct SSH to `vm102`, `ct104`, and GitHub (`origin`). |
| **Laptop Workspace** | `elib-G5-5590` (`192.168.0.149`) | `/home/elib/Documents/Pi4/Website` | Secondary local checkout (`~/.nvm/versions/node/v24.18.0/bin`). |
| **Canonical Homelab Git** | **CT 107 (`research-hub` / `git.internal`)** | Web: `http://192.168.0.111:3000/elib/website`<br>SSH: `ssh://git@git.internal:2222/elib/website.git` | Forgejo 10 canonical repository (`forgejo` remote). |
| **24/7 Live Dev Preview** | **VM 102 (`antigravity-vm`)** | Preview: **`http://192.168.0.106:4321`**<br>Path: `/home/agent/workspace/Website` | Runs `website-dev.service` (`npm run dev -- --host 0.0.0.0 --port 4321`). |
| **Cross-Device SMB3 Share** | **CT 106 (`fileshare`)** | `~/Shared/Projects/Website` | Synced via `scripts/sync-homelab.sh` (`rsync` excluding `.git`, `node_modules`, `dist`). |
| **Homelab FastAPI Backend** | **CT 104 (`apps-hub`)** | Public: **`https://api.eliburgessconsulting.com`**<br>LAN: **`http://192.168.0.108:8006`**<br>Path: `/opt/apps/website-api` | `website-api.service` + `cloudflared.service`. SQLite WAL (`inquiries.db`), honeypot, rate limiting, Pushover (with 1-tap `mailto:` reply action) + Gmail API Inbox import (`gmail_token.json` `0600`, `Reply-To` visitor) + optional `ntfy`/`Discord`, and sanitized project telemetry. |
| **Public Cloud Edge** | **Cloudflare Workers Static Assets** | **`https://eliburgessconsulting.com`**<br>**`https://www.eliburgessconsulting.com`** | Auto-deploys from GitHub `ElijahBurgess/ElijahBurgess.github.io` via [`wrangler.jsonc`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/wrangler.jsonc). |

---

## 2. Sleek Technical Studio UI & Anti-Bloat Rules

1. **Brand Identity & Canonical URL Convention:**
   - **Primary Display Brand:** **`Eli Burgess`** / **`Eli Burgess Consulting`** (operating legally through **`Burgess Meditation LLC`**). Keep `Elijah Burgess` / `Elijah Burgess Consulting` in JSON-LD `alternateName` arrays, `public/llms.txt`, and external profile URLs (`github.com/ElijahBurgess`, `linkedin.com/in/elijah-burgess`). Never rename the Cloudflare Worker (`"name": "elijahburgess-github-io"` in `wrangler.jsonc`).
   - **Canonical Host & Trailing Slashes:** Canonical host is **`https://www.eliburgessconsulting.com`** and all extensionless routes use **trailing slashes** (`/`). `worker/index.js` + `wrangler.jsonc` (`html_handling: "force-trailing-slash"`) perform single-hop `301` redirects from apex and slashless paths to `https://www.eliburgessconsulting.com/<path>/` while keeping `/google43c3fa07e4f754c4.html` `200 OK` on both hosts. `astro.config.mjs` mirrors trailing-slash redirects on `VM 102` dev preview (`:4321`).
   - **Single Source of Homepage Copy (`<= 450` words):** All homepage headlines, service descriptions, project summaries, bio copy, FAQs, and contact copy live in [`src/data/site-content.ts`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/src/data/site-content.ts). `.astro` homepage components (`Hero`, `ServicesLedger`, `ProjectsGrid`, `BioSection`, `FaqAccordion`, `IntakeSection`) MUST NOT contain hardcoded marketing prose.
2. **Homepage Layout & Site Architecture (`Hero → Services → Projects → Bio → FAQ → Contact`):**
   - **Design Tokens:** Defined in [`src/styles/tokens.css`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/src/styles/tokens.css) (`--bg-canvas: #080b10`, `--bg-panel: #0e131d`, `--bg-elevated: #131a27`, `--border-hairline: rgba(255, 255, 255, 0.16)`).
   - **Homepage Flow:** `Hero` (`Hero.astro` with circular `Eliheadshot-avatar.jpg` + availability pill + 3 value boxes) → `01 / Services` (`ServicesLedger.astro`) → `02 / Proven Systems` (`ProjectsGrid.astro`, `--bg-elevated`) → `03 / Bio & Track Record` (`BioSection.astro`, 2-panel split) → `04 / FAQ` (`FaqAccordion.astro` + `FAQPage` JSON-LD) → `05 / Contact` (`IntakeSection.astro`, live Google Calendar/Meet scheduler + inquiry form with 30-day first-touch UTM attribution).
   - **Buyer-Intent Service Routes (`ServiceLayout.astro`):**
     - `/ai-consulting-madison-wi/`
     - `/services/workflow-automation/`
     - `/services/personal-ai-training/`
   - **Self-Serve Booking Portal:** `/booking/manage/` (`noindex, nofollow`, `no-referrer`, `Cache-Control: private, no-store`, excluded from `sitemap-0.xml`).
   - **Project Subpages (`src/pages/projects/*.astro`):** Inherit [`src/layouts/ProjectLayout.astro`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/src/layouts/ProjectLayout.astro) (`<= 250` words of bordered architectural prose + interactive explorer/telemetry/launchers).
   - **AI / Search Discovery:** [`public/llms.txt`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/public/llms.txt), [`public/robots.txt`](file:///home/elib_fedora/Antigravity/Dashmanager/Website/public/robots.txt), and unified JSON-LD `@graph` in `BaseLayout.astro`.
3. **Untouchable Production Routes:**
   - `/toddler-touch-screen-lock-privacy/` (`public/toddler-touch-screen-lock-privacy/index.html`) — required for Google Play Store compliance (`com.burgessmeditation.touchguard`). Never rename or remove.
   - `https://arena.eliburgessconsulting.com` (`CT 105`) & `/projects/deal-hunter/` interactive explorer.

---

## 3. Thinking-Agent Orchestrator Pipeline

When extending or redesigning sections:
1. **Thinking Orchestrator (Parent Frontier Model)** updates `src/data/site-content.ts` and `src/styles/tokens.css` first.
2. **Disjoint Single-Tier Subagents (`<= 4` parallel, `EnableSubagentTools: false`)** implement isolated components (`[tier:heavy]` for complex multi-file UI/JS; `flash` for webhooks, copy checks, and QA).
3. **Verification Gate:** Run `npm run build`, verify word/card budgets and compliance routes on `dist/`, inspect desktop + mobile Playwright screenshots visually, then deploy via `bash scripts/sync-homelab.sh`.
