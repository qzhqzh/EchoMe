# EchoMe Web Console

The Vue console for EchoMe's personal memories and project context: authoring, review, project knowledge, diagnostics, and quality evaluation.

## Install the deployable npm package

`echome-web` contains the prebuilt static console. It is a deployable site, not a JavaScript API. Use a matching EchoMe Hub. The knowledge workbench requires database revision 021 or later.

Download the [v1.11.0 Web package](https://github.com/qzhqzh/EchoMe/releases/download/v1.11.0/echome-web-1.11.0.tgz) and verify its checksum against the release asset digest. Then run the following commands.

```bash
npm install ./echome-web-1.11.0.tgz
mkdir -p /srv/echome-web
cp -R node_modules/echome-web/dist/. /srv/echome-web/
```

Serve `/srv/echome-web` at the site root. Configure SPA fallback to `index.html` and proxy `/api/` to the Hub; the packaged `nginx.conf` is an example for a Docker network where the Hub is named `hub` and listens on port 20000. Change its upstream if your Hub has a different address. The site should use HTTPS outside a trusted local network.

The npm package has no runtime npm dependencies. It includes only `dist/`, this README, the Nginx example, and the MIT license.

## Tech Stack

- **Vue 3** + TypeScript
- **Vite** (dev server + bundler)
- **Tailwind CSS** (utility-first styling)
- **Vue Router** (client-side routing)

## Getting Started

### Prerequisites

- Node.js 20+ (matches repository CI)
- EchoMe Hub running on port 20000 (or configure via login page)

### Install dependencies

```bash
cd web
npm ci
```

### Development

```bash
npm run dev
```

The dev server starts on `http://localhost:3000` and proxies `/api` requests to `http://localhost:20000`.

### Production Build

```bash
npm run build
```

Output is in `dist/`. Serve statically with any web server.

## Configuration

On the login page, you can configure:

- **GitHub login**: The default authentication flow; configure OAuth on the Hub first.
- **Manual token login**: An optional entry for an existing EchoMe token. Current user login issues JWTs; a shared token in `.env` is a legacy compatibility path.
- **Hub URL**: An advanced setting for a different API origin; otherwise requests use the same origin and the development proxy.

The browser stores the token, user metadata, and optional API base in `localStorage`. See the [deployment guide](../docs/deployment.md) for Hub configuration.

Token login verifies `/api/v1/auth/me` before saving the session. Paste only the token value for the selected Hub. An invalid token leaves the form open with an error; successful login returns to the requested page. Public health checks do not verify credentials.

For login regression checks, with Python Playwright and Chromium available, run `python scripts/smoke_web_login.py --base-url http://127.0.0.1:3000` from the repository root against a running console. The check exercises the mobile form, rejected credentials, safe return paths, session expiry, and OAuth/CLI callbacks using synthetic API responses; it needs no real token and does not modify Hub data.

## Features

- **Dashboard**: Overview with memory counts, type distribution, and quick search
- **Memories**: Full CRUD with filters (type, layer, status, tags), search, pagination
- **Memory Detail**: View/edit/delete with full metadata display
- **Review Queue**: Approve or reject AI-suggested memories
- **Card Library**: Organize habit, skill, and knowledge cards; review existing memories at `/cards/memories` or swipe each category at `/cards/{habits,skills,knowledge}/review`. All decks use the same underlying-memory judgment, so a memory shown in multiple decks is reviewed once. The deck records helpful/not-useful judgments and sends incorrect memories to `pending` for correction. It supports touch swipes and explicit buttons.
- **Projects**: Create/edit projects, configure Git remote and path patterns, and browse associated memories
- **Project Workspace**: Inspect artifacts, constraints, context, and project quality evaluation
- **Diagnostics**: Memory graph, retrieval debugging, Context Runs/Outcomes, and Memory Eval
- **Memory Sleep**: Review proposals and inspect derived/source relationships
- **Market and Admin**: Public memory sharing and role-gated user administration

## Architecture

```
src/
├── api/client.ts      # Typed API client with auth handling
├── stores/
│   ├── auth.ts        # Token, user metadata, and API base management
│   └── toast.ts       # Toast notification state
├── components/        # Reusable UI components
├── views/             # Page-level components
├── types.ts           # TypeScript interfaces + color maps
├── router.ts          # Vue Router config with auth guard
└── styles/main.css    # Tailwind + custom component classes
```

## Design

- Dark theme (slate palette) by default
- Color-coded memory types, layers, and statuses
- Responsive with mobile sidebar
- Toast notifications for all actions
- Skeleton loading states
