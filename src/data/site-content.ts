export interface NavItem {
  label: string;
  href: string;
}

export interface HeroPillar {
  label: string;
  title: string;
  detail: string;
}

export interface ProjectEntry {
  slug: string;
  title: string;
  summary: string;
  stack: string[];
  href: string;
  liveUrl?: string;
  liveLabel?: string;
  featured: boolean;
  statusEndpoint?: string;
  statusDefaultLabel?: string;
}

export interface ServiceEntry {
  id: string;
  tierValue: string;
  title: string;
  audience: string;
  scopeAnchor: string;
  summary: string;
  outcomes: string[];
  detailHref: string;
  detailLabel: string;
}

export interface BioFact {
  label: string;
  value: string;
}

export interface BioAchievement {
  title: string;
  detail: string;
}

export interface FaqItem {
  question: string;
  answer: string;
}

export const siteMeta = {
  name: 'Eli Burgess',
  legalPersonName: 'Elijah Burgess',
  shortName: 'Eli Burgess',
  brand: 'Eli Burgess Consulting',
  siteUrl: 'https://www.eliburgessconsulting.com',
  email: 'elib@eliburgessconsulting.com',
  linkedin: 'https://www.linkedin.com/in/elijah-burgess',
  github: 'https://github.com/ElijahBurgess',
  location: 'Madison, WI · Remote Nationwide',
  defaultTitle: 'Eli Burgess — AI Consulting, Workflow Automation & 1-on-1 Coaching',
  defaultDescription:
    'Practical AI consulting, custom workflow automation, and 1-on-1 AI training and coaching for businesses and individuals in Madison, WI and remotely.',
};

export const navItems: NavItem[] = [
  { label: 'Services', href: '/#services' },
  { label: 'Projects', href: '/#projects' },
  { label: 'Bio', href: '/#bio' },
];

export const footerServiceLinks: NavItem[] = [
  { label: 'Madison AI Consulting', href: '/ai-consulting-madison-wi/' },
  { label: 'Workflow Automation', href: '/services/workflow-automation/' },
  { label: 'Personal AI Training', href: '/services/personal-ai-training/' },
];

export const heroContent: {
  roleTitle: string;
  availability: string;
  location: string;
  headline: string;
  subhead: string;
  primaryCta: { label: string; href: string; tier: string };
  secondaryCta: { label: string; href: string };
  projectsCta: { label: string; href: string };
  trustStrip: string[];
  pillars: HeroPillar[];
} = {
  roleTitle: 'AI & Workflow Consultant · Systems Builder',
  availability: 'Taking Business & Individual Clients',
  location: 'Madison, WI · Serving Clients Remotely & Locally',
  headline:
    'Practical AI consulting, custom automation, and hands-on workflow training.',
  subhead:
    'I partner with businesses, teams, and individuals to pinpoint where manual workflows break down—then build governed AI tools, clean automations, and durable habits that save hours every week without SaaS bloat.',
  primaryCta: {
    label: 'Book a Free 30-Min Call',
    href: '#contact',
    tier: 'Business AI Consulting',
  },
  secondaryCta: { label: 'Explore Services', href: '#services' },
  projectsCta: { label: 'View Projects', href: '#projects' },
  trustStrip: [
    '7+ years · 150+ clients across 15+ countries',
    '100% code & workflow ownership',
    'No recurring SaaS lock-in',
  ],
  pillars: [
    {
      label: 'For Businesses & Teams',
      title: 'Custom AI & Ops Automation',
      detail:
        'Replace spreadsheet bottlenecks and repetitive admin with reliable Python, API, and governed LLM pipelines.',
    },
    {
      label: 'For Individuals',
      title: '1-on-1 AI Setup & Coaching',
      detail:
        'Adopt modern AI agents, set up private workflows around your real tasks, and build consistent execution.',
    },
    {
      label: 'How I Build',
      title: 'Governed, Practical & Owned',
      detail:
        'Human-in-the-loop guardrails, clear documentation, and full handoff—no vendor hype or lock-in.',
    },
  ],
};

export const servicesContent: {
  sectionLabel: string;
  heading: string;
  localGuideLabel: string;
  localGuideText: string;
  localGuideHref: string;
  items: ServiceEntry[];
} = {
  sectionLabel: '01 / Services',
  heading: 'AI consulting & coaching for businesses and individuals',
  localGuideLabel: 'Madison & Dane County',
  localGuideText:
    'Looking for local in-person or hybrid AI consulting in Wisconsin? Read the Madison, WI AI Consulting guide',
  localGuideHref: '/ai-consulting-madison-wi/',
  items: [
    {
      id: 'consulting',
      tierValue: 'Business AI Consulting',
      title: 'Business AI & Automation',
      audience: 'For small businesses, nonprofits & teams',
      scopeAnchor: 'Free 30-min call · Fixed-scope audit or 1–2 week sprint',
      summary:
        'Hands-on workflow audits followed by custom automations, API integrations, and governed AI tools that cut hours of manual admin.',
      outcomes: [
        'Billing, scheduling & document automation',
        'Governed AI extraction & Maker-Checker QA',
        'Full code, SOPs & team training handoff',
      ],
      detailHref: '/services/workflow-automation/',
      detailLabel: 'Service Guide →',
    },
    {
      id: 'advisory',
      tierValue: 'Individual AI Training',
      title: 'Personal AI Setup & Training',
      audience: 'For individuals, founders & researchers',
      scopeAnchor: 'Free 30-min call · Single pair-build or multi-session pack',
      summary:
        '1-on-1 pair-building to set up modern AI agents, custom dashboards, and private local or cloud workflows tailored to your daily work.',
      outcomes: [
        'Live pair-building on your actual tasks',
        'Claude, Gemini & agentic workflow setup',
        'Practical tools you own without bloat',
      ],
      detailHref: '/services/personal-ai-training/',
      detailLabel: 'Training Guide →',
    },
    {
      id: 'coaching',
      tierValue: '1-on-1 Coaching',
      title: '1-on-1 Execution Coaching',
      audience: 'For professionals, builders & leaders',
      scopeAnchor: 'Free 30-min call · 8- or 16-session roadmap',
      summary:
        'Focused 1-on-1 coaching combining Motivational Interviewing with structured workflow design to clear bottlenecks and sustain momentum.',
      outcomes: [
        'Structured 8- or 16-session roadmaps',
        'Durable focus, planning & execution habits',
        'Tools designed for long-term self-reliance',
      ],
      detailHref: '/services/personal-ai-training/#execution-coaching',
      detailLabel: 'Coaching Guide →',
    },
  ],
};

export const projectsContent: {
  sectionLabel: string;
  heading: string;
  items: ProjectEntry[];
} = {
  sectionLabel: '02 / Proven Systems',
  heading: 'Shipped client workflows & live software',
  items: [
    {
      slug: 'coaching-payment-tracker',
      title: 'Operations & Billing Sync',
      summary:
        'Self-hosted operations pipeline reconciling Google Calendar sessions into Square invoices behind a 1-click LAN approval gate—cutting weekly billing admin from ~45 min to under 1 min.',
      stack: ['Python', 'Calendar API', 'Square API'],
      href: '/projects/coaching-payment-tracker/',
      liveUrl: '/projects/coaching-payment-tracker/#staging-demo',
      liveLabel: 'Try Staging Demo',
      featured: true,
      statusDefaultLabel: '1-Click Review Gate',
    },
    {
      slug: 'research-hub',
      title: 'Local-First AI Research Hub',
      summary:
        'Private FastMCP retrieval server unifying sub-10ms Zoekt code search across 59 repos with 135K+ DuckDB BM25 arXiv abstracts and BLAST+ genomics—zero cloud data leakage.',
      stack: ['FastMCP', 'DuckDB BM25', 'Zoekt'],
      href: '/projects/research-hub/',
      liveUrl: '/projects/research-hub/#telemetry',
      liveLabel: 'View Index Telemetry',
      featured: true,
      statusEndpoint: '/api/research/status',
      statusDefaultLabel: 'Private MCP Server',
    },
    {
      slug: 'deal-hunter',
      title: 'eBay Hardware Deal Hunter',
      summary:
        'Live OAuth 2.0 eBay valuation feed with listing photos, grouped hardware tiers, and rolling P20 price ceilings in SQLite WAL.',
      stack: ['Python', 'SQLite WAL', 'FastAPI'],
      href: '/projects/deal-hunter/',
      liveUrl: '/projects/deal-hunter/#explorer',
      liveLabel: 'Live Listings',
      featured: false,
      statusEndpoint: '/api/deal-hunter/summary',
      statusDefaultLabel: 'Live Feed',
    },
    {
      slug: 'boredgamer-arena',
      title: 'BoredGamer Arena (RL + Rust)',
      summary:
        'Multiplayer strategy arena powered by zero-copy Rust engines, self-play RL, IS-MCTS search, and ONNX bots over WebSockets.',
      stack: ['Rust · PyO3', 'ONNX RL', 'WebSockets'],
      href: '/projects/boredgamer-arena/',
      liveUrl: 'https://arena.eliburgessconsulting.com',
      liveLabel: 'Play Live',
      featured: false,
      statusEndpoint: '/api/arena/status',
      statusDefaultLabel: 'Interactive Demo',
    },
    {
      slug: 'toddler-touch-screen-lock',
      title: 'Toddler Touch Screen Lock',
      summary:
        'Published offline Android utility using hardware-key unlock sequences and accessibility overlays to block accidental screen input.',
      stack: ['Kotlin', 'Android', 'Google Play'],
      href: '/projects/toddler-touch-screen-lock/',
      liveUrl:
        'https://play.google.com/store/apps/details?id=com.burgessmeditation.touchguard',
      liveLabel: 'Google Play',
      featured: false,
    },
  ],
};

export const bioContent: {
  sectionLabel: string;
  heading: string;
  bioBoxLabel: string;
  bioBoxTitle: string;
  paragraph: string;
  facts: BioFact[];
  achievementsLabel: string;
  achievementsTitle: string;
  achievements: BioAchievement[];
} = {
  sectionLabel: '04 / Bio & Track Record',
  heading: 'Software delivery grounded in real-world operations',
  bioBoxLabel: 'About Eli',
  bioBoxTitle: 'AI builder, operator & coach',
  paragraph:
    'I’m Eli Burgess, an independent AI consultant, software builder, and coach based in Madison, Wisconsin. Over seven years running my own practice alongside custom engineering, I’ve specialized in sitting down with business owners, researchers, and individuals to find where manual workflows break down—and building governed Python, React, Rust, and AI tools that fix the bottleneck. I hold an M.S. in Management & Leadership (WGU) and serve as Board Co-Treasurer for a Madison nonprofit.',
  facts: [
    {
      label: 'Engineering Stack',
      value: 'Python, TypeScript, React, Rust (Tauri / PyO3), SQL, FastAPI, Linux',
    },
    {
      label: 'AI & Governance',
      value: 'Claude, Gemini, FastMCP, Maker-Checker QA & Human-in-the-Loop',
    },
    {
      label: 'Leadership & Education',
      value: 'M.S. Management & Leadership (WGU) · ADKAR Change Adoption',
    },
    {
      label: 'Client Track Record',
      value: '7+ years · 150+ clients coached & trained across 15+ countries',
    },
  ],
  achievementsLabel: 'Recent Builds',
  achievementsTitle: 'Selected AI & software highlights',
  achievements: [
    {
      title: 'FinDash & Maker-Checker AI Auditing',
      detail:
        'Built an 8-endpoint Plaid financial analytics suite paired with segregated Maker-Checker AI verification to audit contract and fee-waiver terms.',
    },
    {
      title: 'Research Lab QA & Sub-10ms MCP Hub',
      detail:
        'Shipped automated viral genomics QA + PCRDash for a UW–Madison researcher, plus a FastMCP server indexing 59 code repos and 135K+ arXiv abstracts.',
    },
    {
      title: 'Rust + ONNX Reinforcement Learning',
      detail:
        'Engineered zero-copy Rust game engines, self-play RL pipelines, and ONNX neural bots serving live multiplayer games at arena.eliburgessconsulting.com.',
    },
    {
      title: 'Zero-Trust Agent Cluster & DashManager',
      detail:
        'Architected a firewall-isolated 24/7 Proxmox/OPNsense AI agent cluster monitored by a lightweight 25 MB Rust/Tauri desktop command deck.',
    },
    {
      title: 'Published Mobile, Web & Ops Software',
      detail:
        'Shipped Google Play (Kotlin) and Chrome Web Store apps (NightMap, TouchGuard), adaptive eBay valuation, and automated Calendar-to-Square billing.',
    },
  ],
};

export const faqContent: {
  sectionLabel: string;
  heading: string;
  bottomCta: {
    prompt: string;
    buttonLabel: string;
    href: string;
    tier: string;
  };
  items: FaqItem[];
} = {
  sectionLabel: '05 / FAQ',
  heading: 'Common questions before booking',
  bottomCta: {
    prompt: 'Still have a question or workflow in mind?',
    buttonLabel: 'Book a Free 30-Min Call →',
    href: '#contact',
    tier: 'Business AI Consulting',
  },
  items: [
    {
      question: 'How are engagements scoped and priced?',
      answer:
        'Every engagement starts with a free 30-minute intro call so we agree on concrete deliverables upfront. Business automation work is scoped as a fixed-fee workflow audit or a targeted 1–2 week build sprint, while 1-on-1 AI training and execution coaching run per session or as 8- and 16-session roadmaps—no surprise hourly overruns.',
    },
    {
      question: 'Can we use AI automation without exposing private business or research data?',
      answer:
        'Yes. I specialize in local-first and governed architectures—including private FastMCP retrieval servers, self-hosted SQLite/FastAPI tools, zero-retention API settings, and Maker-Checker human approval gates—so confidential documents and client data stay under your control.',
    },
    {
      question: 'Do we own the code, or are there recurring license fees?',
      answer:
        'You own 100% of the code, scripts, databases, and SOP documentation. There are no proprietary license fees or mandatory retainers; lightweight pipelines are built to run cleanly on hardware or cloud accounts you already control.',
    },
    {
      question: 'Do I need a technical background to work together?',
      answer:
        'No. Workflow audits, custom builds, and 1-on-1 training are designed around your actual daily work in plain language—whether you run a small business, manage a nonprofit, lead academic research, or want practical personal AI habits.',
    },
    {
      question: 'What happens on the free 30-minute intro call?',
      answer:
        'It is a practical, zero-pressure Google Meet conversation. We walk through the bottleneck or goal you want to solve, separate what is genuinely worth automating from what should stay simple, and map out a clear next step you can use right away.',
    },
  ],
};

export const contactContent = {
  sectionLabel: '03 / Contact',
  heading: 'Book a free 30-min call or send a note',
  subhead:
    'Pick a live Google Meet slot directly from my calendar or drop a short message—I read every note personally and reply within one business day.',
  roleHighlights: [
    {
      label: 'Who I Work With',
      value: 'Small & Midsize Businesses · Nonprofits · Research Teams · Individuals',
    },
    {
      label: 'Engagement Formats',
      value: 'Fixed-Scope Audits · 1–2 Week Build Sprints · 1-on-1 Training & Coaching',
    },
  ],
  guarantees: [
    '100% code & workflow ownership',
    'No recurring SaaS or retainer lock-in',
    'Personal reply within 1 business day',
  ],
  topics: [
    'Business AI Consulting',
    'Individual AI Training',
    '1-on-1 Coaching',
    'General Inquiry',
  ],
  booking: {
    tabBookLabel: 'Book a Call',
    tabMessageLabel: 'Send a Message',
    callTitle: 'Free 30-Min Intro Consult',
    callPlatform: 'Google Meet · Live Calendar',
    notesPlaceholder: 'Optional: what workflow or goal would you like to discuss?',
    submitLabel: 'Confirm 30-Min Call',
    trustNote: 'Free · Auto Google Meet invite · 1-click reschedule or cancel',
  },
};
