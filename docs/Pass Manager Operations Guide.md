# pass_mgr Operations Guide

> **Rewritten against built reality — 2026-12-04.** This
> document replaces the previous version wholesale. SOPS + Age are
> fully retired; Fernet is the whole and sole vault mechanism. The old
> edition (sops mirror, `bin/` binaries, mixed-method configs) is
> extinct — nothing below references it.

| **Key** | **Value** |
| --- | --- |
| Audience | New joiners, security reviewers, and anyone provisioning the tooling on a fresh machine |
| Scope | Machine provisioning (keys), secret lifecycle (scan/list), recovery |
| Status | ACTIVE |

---

## 1. Mental Model

Four principles, stated plainly:

1. **One vault per environment, one key per environment.** Laptop
   secrets live in a vault sealed with the laptop's Fernet key; prod
   secrets in a different vault with prod's key. The laptop key cannot
   decrypt prod's vault (and vice versa). Containment limits any
   single-compromise blast radius to one environment.

2. **Keys live outside the project tree** — in `~/.dpl/keys/<env>/`.
   They never travel with the repository. The vault *can* travel with
   the tree (ciphertext, symmetric), but the key is provisioned
   per-machine via `setup_secrets.sh`.

3. **Two independent key materials, two independent blast radii:**
   - the **password vault** (`secrets/secrets.fernet.bin`), unlocked by
     `~/.dpl/keys/<env>/fernet/key`;
   - the **staging-key bin** (`secrets/stg_keys-<env>.bin`), unlocked by
     its OWN master key at `~/.dpl/keys/<env>/stg_keys/key`. Same
     ceremony, separate lock — a compromise of one key never exposes
     the other vault.

4. **Passwords enter only through the masked prompt** — no human ever
   authors a plaintext secret file. `scan` is the only way to add,
   rotate, or delete secrets. No plaintext ever touches disk: Fernet
   encrypts in memory before writing the sealed envelope.

## 2. What Lives Where

| Artifact | Location | Created when |
| --- | --- | --- |
| Fernet master key | `~/.dpl/keys/<env>/fernet/key` | `setup_secrets.sh` (machine provisioning) |
| stg_keys master key | `~/.dpl/keys/<env>/stg_keys/key` | `setup_secrets.sh` (machine provisioning) |
| Password vault | `config/<env>`-resolved `secrets/secrets.fernet.bin` | **First `vault.sh scan`** — an absent vault is an empty tree; absent is legal |
| Staging-key bin | `secrets/stg_keys-<env>.bin` | **First extraction run** — `provision()` creates it on first use; absent is legal until you extract |
| Vault config | `config/<env>/secrets/pass_mgr.yaml` | Copied from `_templates/` by the operator |
| Backups | `secrets/backups/` | Automatic, before every vault write; pruned to the last N |

Keys are provisioned eagerly; **vaults are born on first use**. A
machine with keys but no bins is correctly provisioned, not broken.

## 3. Provisioning a Machine (Step 0)

Prerequisite: the `dpl` conda environment active (`conda activate dpl`)
— the setup script shells out to Python's `cryptography` package and
prefers the active environment's interpreter.

```bash
./setup_secrets.sh
```

Expected flow: it resolves the active environment from
`config/environment.yaml` (development on the laptop), shows the
default key locations, asks **Accept defaults? (y/n)**, then:

```
Fernet key already exists at ~/.dpl/keys/<env>/fernet/key - skipping (protected).
Generating stg_keys master key...
Setup complete for '<env>'.
```

Existing keys are NEVER overwritten (protected); the script only fills
gaps. It then reminds you of the one config edit it cannot do for you:

Put in `config/<env>/secrets/pass_mgr.yaml`:

```yaml
methods:
  fernet:
    key_file: ~/.dpl/keys/<env>/fernet/key
    encrypted_file: secrets/secrets.fernet.bin
```

**Known Issue:** machines provisioned before the
key-path convention moved may carry a legacy `~/.dpl-keys/...` entry in
their machine-local `pass_mgr.yaml`. Symptom: `VAULT ERROR: fernet key
file missing at ~/.dpl-keys/...`. Fix: the one-line `key_file` edit
above. Local config is gitignored — no repo sweep can see it, so this
bite is documented here instead.

Then certify the machine:

```bash
./run_offline_tests.sh    # macOS / Linux — GREEN means certified
```

## 4. The vault.sh Command Surface

No environment argument anywhere — the active environment folder is
discovered from `config/environment.yaml` (the one and only
declaration).

```bash
./vault.sh                  # usage help
./vault.sh list             # secret NAMES only, never values
./vault.sh scan --dry-run   # show planned actions, change nothing
./vault.sh scan             # the ONLY way to change secrets
```

### `list`

Prints every secret name in the vault. Values are never printed, by
design — name-level visibility is enough to debug credential wiring.

### `scan` — the only write path

Decrypts the vault in memory, cross-checks every extractor
`credential_ref` against the `pass_mgr.yaml` declarations for the
active environment, and syncs the vault to match:

- **Declared but absent** → you are prompted (masked, confirmed by
  re-typing) for the password; existing secrets pass through as data —
  you are prompted only for the new ones.
- **Present but undeclared** → reported (and removed from the vault —
  sync means the vault mirrors the configs exactly).
- **Rotating** → `scan` again with the new value at the prompt; the
  backup trail in `secrets/backups/` holds the previous envelope.

**Always `scan --dry-run` first** — preview the plan, then commit it:

```bash
./vault.sh scan --dry-run   # preview
./vault.sh scan             # execute
```

### Adding a new application (the "fifth app" scenario)

Add its connection + `credential_ref` to the extractor config, add its
name to the `secrets:` section of `pass_mgr.yaml`, then
`scan --dry-run` → `scan`. You are prompted only for the new
password; existing secrets pass through untouched.

## 5. Failure Cheat-Sheet

| Symptom | Meaning / fix |
| --- | --- |
| `VAULT ERROR: fernet key file missing at ~/.dpl-keys/...` | Legacy `key_file` entry in machine-local `pass_mgr.yaml` — apply the §3 config edit |
| `VAULT ERROR: fernet key file missing at ~/.dpl/keys/...` | Keys not provisioned — run `./setup_secrets.sh` |
| `VAULT ERROR: no Python found with PyYAML installed` | Wrong interpreter on PATH — `conda activate dpl` (the script prefers the active environment's Python) |
| `fernet decryption failed for ... - wrong key or corrupted envelope` | Key/vault mismatch — restore from `secrets/backups/` or re-seal: `scan` re-writes the envelope from configs + prompts |
| `pass_mgr: fernet envelope not found` | The vault hasn't been created yet — this is LEGAL before the first `scan` (§2); run `./vault.sh scan` |
| `stg_keys master missing` before extraction | Run `./setup_secrets.sh` — the extraction's first `provision()` needs the master key; it creates the bin itself |

## 6. Recovery & Rollback

- **Bad rotate / corrupted vault:** every `scan` that writes first drops
  a timestamped copy into `secrets/backups/` (retention-pruned). Restore
  = copy the wanted backup over `secrets/secrets.fernet.bin` — or simply
  re-scan and re-enter; the vault is fully reconstructible from
  configs + prompts.
- **Lost machine key, vault survives elsewhere:** keys never travel
  with the repo, so a lost key with no other key copy means the vault
  is unrecoverable ciphertext by design (blast-radius containment) —
  re-provision keys and re-scan.
- **Sops-era remnants on disk** (`secrets/secrets.sops.yaml`,
  `secrets/backups/` sops-era files): inert leftovers of the retired
  mechanism; delete or archive offline at the owner's discretion.

## 7. Policy Statements (verbatim rules)

1. Secrets enter via the masked prompt only; no plaintext secret files,
   ever.
2. `scan --dry-run` precedes every real `scan`.
3. Keys live outside the tree; vaults may travel; neither is committed
   to git in plaintext form (vaults are ciphertext by design;
   `secrets/` content is gitignored).
4. Credentials are never logged, never printed, never embedded in
   config values — `credential_ref` points at the vault, and the vault
   resolves at call time.
5. The Fernet key file and stg_keys master are chmod 600; their parent
   directories 700.

## 8. Related Documents

- `docs/Staging Encryption Operator Guide.md` — the stg_keys bin from
  the extraction side (provision/reuse, never-regenerate)
- `docs/Email Service Operator Manual.md` — SMTP credential handling via
  the same `credential_ref` pattern
- `README.md` — environment setup (§Environment Setup) and the
  key-vs-vault creation timing in the project-structure tree

