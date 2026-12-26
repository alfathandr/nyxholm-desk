# Nyxholm Desk

Aplikasi trading Nyxholm dengan backend sendiri. Kemajuan ada di `docs/status.md`.

| Bagian | Isi |
|---|---|
| `apps/web` | Next.js, PWA. Dari `nyxholm-trading` |
| `apps/gateway` | Gateway Go. Dari `nyxholm` |
| `apps/trading-engine` | Engine Python. Dari `nyxholm` |
| `api/` | Kontrak OpenAPI gateway |
| `docs/rencana.md` | Struktur, database, hak akses, fase |
| `docs/postgres.md` | Database: test, skema, cadangan, pemulihan |
| `docs/deploy.md` | Memasang di VPS, memantau, cadangan, kembali ke versi lama |
| `docs/status.md` | Kemajuan dan bukti tiap fase |

## Menjalankan test

Test engine dan gateway butuh PostgreSQL 16 di port 5433. Cara menyalakannya ada di `docs/postgres.md`.

```bash
cd apps/web && pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm test && pnpm build && pnpm e2e --trace off
```

Aplikasi di depan gateway asli, setelah `pnpm build`:

```bash
cd apps/web && scripts/uji-gateway.sh
```

```bash
cd apps/trading-engine && python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio pytest-xdist ruff time-machine && PYTHONPATH=. .venv/bin/pytest -q -n 4 tests
```

```bash
cd apps/gateway && go test ./...
```

## Mengambil fitur baru dari nyxholm-trading

```bash
git fetch https://github.com/alfathandr/nyxholm-trading main && git merge -X subtree=apps/web FETCH_HEAD
```

`CLAUDE.md`, `README.md`, `.github`, dan `deploy` memakai versi repo ini bila bentrok.
