# Example context pack: Northwind Cloud (synthetic)

A context pack is your product knowledge as plain files, versioned next to your config.
Point `context_pack:` in `firstline.yaml` at a directory shaped like this one. Relative paths
are resolved from the directory that holds the config file.

| File | Used by | What it holds |
|------|---------|---------------|
| `routing.yaml` | triage lane | Deterministic routing rules, checked before the model. A `final: true` rule skips the model call. |
| `kb/*.md` | assist lane | Knowledge base articles. The first `# ` heading is the title; the assist note links matching articles. |
| `glossary.md` | lanes | Product terms. |
| `teams.yaml` | (Phase 1) | Which team owns each route and where to notify it. |
| `repos.yaml` | investigate lane (code reading) | Repos the agent may read: name, clone URL, default branch, description, include/exclude globs, and `match` (the routes, labels, components and keywords that pick a repo for a case). Run `firstline code sync` to fetch them. |

Everything here is fictional (`acme.example`, `example.com`). Replace it with your own product's
rules and articles; keep secrets and customer data out of the pack.
