# Genetics Results Suite - Kubernetes Deployment

Terraform/Kubernetes deployment for the genetics results suite.

Runbooks that name projects, hosts and users are kept out of this public repository: any `docs/` path referred to here that is not in this repository lives at the same path in the private [genetics-results-suite-internal](https://github.com/fulltiltgenomics/genetics-results-suite-internal).

## Architecture

```
Internet → GKE Ingress (HTTPS, Google-managed certs)
           └── /*  → auth-gateway (nginx, port 8080)
                     ├── /oauth2/*  → oauth2-proxy (OIDC/Google login, port 4180)
                     ├── /auth/*    → keycloak      (login UI + OIDC, port 8080) — on by default,
                     │                 ENABLE_KEYCLOAK=false turns it off (see docs/keycloak-apple-signin.md),
                     │                 plus its RFC 8414 path-insertion metadata under /.well-known/
                     │                 and, of its client-registration endpoints, only the OIDC one
                     │                 (any other path containing clients-registrations → 404)
                     ├── /api/*     → bff           (port 5000) → results-api — browser oauth2 traffic;
                     │                 bearer-token requests bypass the BFF and hit results-api
                     │                 (FastAPI, port 4000) directly. /api/v1/ld,
                     │                 /api/v1/gene_annotation, /api/v1/gene_constraint and
                     │                 /api/v1/gtex_expression are the exceptions: the BFF proxies
                     │                 them out to the external LD API (LD_API_URL), mygene.info
                     │                 (MYGENE_API_URL), gnomAD (GNOMAD_API_URL) and the GTEx
                     │                 portal (GTEX_API_URL), because the frontend CSP forbids
                     │                 off-origin fetches
                     ├── /chat/v1/* → chat-backend  (FastAPI, port 8000); also exact /status
                     ├── /provision/* → chat-backend (partner user provisioning, no oauth2 session)
                     ├── /mcp       → mcp-server    (MCP streamable HTTP, port 8080) — bearer token auth
                     └── /*         → frontend      (nginx, port 3000)

Internal only (ClusterIP + NetworkPolicy):
  ├── db-api            (BigQuery proxy, port 8080) — from chat-backend, mcp-server + sandbox
  ├── rag-service       (RAG retrieval, port 8000)  — only from chat-backend + mcp-server
  ├── keycloak-postgres (Keycloak DB, port 5432)    — from keycloak + keycloak-postgres-backup
  ├── sandbox           (code execution, port 8080) — from chat-backend ONLY; egress limited to
                                                      db-api + results-api; one of the
                                                      namespace's two Egress policies. Its
                                                      NetworkPolicies are applied
                                                      unconditionally (inert while no pod
                                                      matches); only the Deployment is gated on
                                                      ENABLE_SANDBOX=true
  └── url-fetcher       (URL fetch, port 8090)      — from chat-backend ONLY; the other one:
                                                      egress is 443 to public addresses, with
                                                      RFC1918, link-local and CGNAT excepted
                                                      (k8s/network-policies/url-fetcher-policy.yaml)
```

## Prerequisites

- [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.14
- [gcloud CLI](https://cloud.google.com/sdk/docs/install) authenticated to your GCP project
- [kubectl](https://kubernetes.io/docs/tasks/tools/)
- [Docker](https://docs.docker.com/get-docker/)
- `python3` with PyYAML (`pip install pyyaml`), `envsubst` and `openssl`. `deploy.sh` parses
  manifests with PyYAML before it applies anything and stops when it is missing.

**Building on Apple Silicon.** The cluster nodes are x86-64 and the build scripts pass no
`--platform`, so export `DOCKER_DEFAULT_PLATFORM=linux/amd64` before building. The `sandbox`
image does not build under emulation (reported, not reproduced here: Polars uses CPU
instructions Rosetta does not emulate, and under qemu the build runs out of memory). Build it
on an x86-64 host, or set `ENABLE_SANDBOX=false` in `.env.<env>` to run the deployment
without the sandbox (see [4. Build and push Docker images](#4-build-and-push-docker-images)).

Set these environment variables (used in examples below):
```bash
export GCP_PROJECT="your-gcp-project-id"
export GCP_REGION="europe-west1"
export REGISTRY="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/genetics-results"
```

`REGISTRY` is optional once terraform is configured — the scripts derive it from the selected
deployment's tfvars. If you do export it and it disagrees with `DEPLOY_ENV` (below), the scripts
stop rather than push across deployments; `unset REGISTRY` or set `REGISTRY_FORCE=1`.

`rollout.sh` and `create-secrets.sh` apply the same rule to the *cluster*: they refuse when
kubectl's current context is not the one the selected deployment's tfvars **states**, in a mandatory
`kube_context` key. They share one implementation, in `scripts/lib/env.sh`. In both, the override is
a `--context` flag rather than an environment variable, so it cannot be exported and inherited by a
later invocation (see [Updating Services](#updating-services) and
[3. Create secrets](#3-create-secrets)). The guard also **freezes** its verdict — `readonly
ACTING_CONTEXT` — and that frozen value, not a rewritable variable, is what every `kubectl
--context` below pins, so nothing sourced after the check (a `.env.<env>` line included) can
re-aim the calls it authorised. Its accepting line names both of the environment-supplied inputs
it trusted: the tfvars it read the key from, and the kubeconfig it resolved the current context
out of — which covers a kubeconfig **inherited from the environment**, not one set by a line inside
`.env.<env>`, since that file is sourced after the line is printed.

> **The threat model is accident, not attack.** `.env.<env>` holds your own API keys and is written
> by whoever runs these scripts; it is gitignored because it is *secret*, not because it is
> *hostile*. `create-secrets.sh` sources it as arbitrary shell in its own process, so nothing
> written inside that script can bound a hostile `.env` — a line in it can redefine any command or
> rewrite `PATH`. The guard bounds **mistakes**: a stray `PATH=` line in a deployment `.env` is
> genuinely plausible, a `KUBECONFIG=` line is possible, and a `kubectl()` shell function is not
> something anyone writes by accident. This is stated in the code at `require_kube_context`.

> **The tfvars files are gitignored, so this key does not arrive with a clone or with a pull.**
> **Both** `rollout.sh` and `create-secrets.sh` refuse — by design — in any checkout whose
> `terraform/terraform.tfvars*` has no `kube_context`, so a fresh checkout can neither roll out a
> service nor write its Secrets until the line is added. Adding it, copied from
> `kubectl config get-contexts -o name`, is the whole fix; `terraform/terraform.tfvars.example`
> carries the line, with a comment, as a template.

## Deployment environments

This repo deploys the suite more than once (`daly`, `daly-staging`, `finngen`). Pick one with
`DEPLOY_ENV`, which selects `terraform/terraform.tfvars.<env>`, `terraform/<env>.tfbackend` and
`.env.<env>`:

```bash
DEPLOY_ENV=daly-staging ./scripts/build-all.sh
DEPLOY_ENV=daly-staging ./scripts/deploy.sh
```

Three lines of `.env.<env>` shape the chat surface a deployment's users get, and they act at
different times: `DEFAULT_TOOL_PROFILE` is rendered into chat-backend by `deploy.sh`, while
`SHOW_TOOLS_CONTROL=false` (the Tools row in the chat options) and `SHOW_TOOLS_BUTTON=false` (the
Tools entry in the "Help and data" menu) are baked into the frontend image by `build.sh`/`build-all.sh`
(`--build-arg SHOW_TOOLS_CONTROL` / `SHOW_TOOLS_BUTTON`), so they need a build, not only a
deploy. All three are documented per deployment in `docs/environments.md`. Tools are also
withdrawn per deployment by flags that are not `.env` lines; `docs/chat-tool-reference.md`
§2a tables them with what each removes.

`daly` and `daly-staging` are separate clusters in the *same* GCP project, so project-scoped
resource names carry `resource_suffix`, and which BigQuery dataset a cluster serves is its own
tfvars key (`bq_dataset`, default `genetics_results`, rendered into db-api and the monitor; `cell_type_expression_release_pointer`, default empty = cell-type expression off, into results-api and, as an on/off flag, chat-backend and mcp-server; `protein_structure_release_pointer`, the same shape for the protein structure layer; `encode_regulatory_enabled`, default false, the claim that this dataset has the ENCODE regulatory hub loaded, into chat-backend and mcp-server). The setup below describes a single deployment; see
[docs/environments.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/environments.md) for the multi-environment rules, the guardrails
against deploying across environments, and the staging bring-up runbook.

## Setup

### 0. Create a bucket for terraform and a terraform service account

Create a bucket:

```
gcloud storage buckets create gs://genetics-results-terraform \
--project=$GCP_PROJECT \
--location=$GCP_REGION \
--uniform-bucket-level-access
```

Or set a different bucket name in [terraform/main.tf](terraform/main.tf)

Create a service account:

```
gcloud iam service-accounts create terraform \
  --display-name="Terraform"
```

Add editor role to it (or granular ones) and give serviceAccountTokenCreator role:

```
gcloud projects add-iam-policy-binding $GCP_PROJECT \
--member="serviceAccount:terraform@$GCP_PROJECT.iam.gserviceaccount.com" \
--role="roles/editor"

# change you@your.org
gcloud iam service-accounts add-iam-policy-binding \
terraform@$GCP_PROJECT.iam.gserviceaccount.com \
--member="user:you@your.org" \
--role="roles/iam.serviceAccountTokenCreator"

# When manage_iam=true, terraform creates a GSA, grants it project-level
# roles, and binds the Workload Identity KSA→GSA relationship. These need
# resourcemanager.projects.setIamPolicy and iam.serviceAccounts.setIamPolicy,
# neither of which is in roles/editor. Grant them explicitly:
gcloud projects add-iam-policy-binding $GCP_PROJECT \
--member="serviceAccount:terraform@$GCP_PROJECT.iam.gserviceaccount.com" \
--role="roles/resourcemanager.projectIamAdmin"

gcloud projects add-iam-policy-binding $GCP_PROJECT \
--member="serviceAccount:terraform@$GCP_PROJECT.iam.gserviceaccount.com" \
--role="roles/iam.serviceAccountAdmin"
```

Impersonate the service account:

```
gcloud auth application-default login --impersonate-service-account=terraform@$GCP_PROJECT.iam.gserviceaccount.com
```

### 1. Initial infrastructure setup

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars.<env>  # set project_id and other values
terraform init -backend-config=<env>.tfbackend
terraform apply -var-file=terraform.tfvars.<env>    # review the plan before confirming
```

(`deploy.sh` does all of this for you from `DEPLOY_ENV` — see `docs/environments.md`. For a
single-deployment instance you may instead keep a bare `terraform.tfvars` and leave `DEPLOY_ENV`
unset.)

`terraform/.terraform.lock.hcl` is tracked, so every checkout runs the same provider versions
against the shared GCS state. A state written by a newer provider than the lock makes `plan`
fail with "managed by newer provider version"; upgrade with `terraform init -upgrade` and
commit the lock change rather than working around it on one machine.

> The tfvars files are gitignored and live only in your main checkout. Terraform refuses to plan
> or apply when none of them is present (`require_tfvars`, default `true`) — otherwise a run from
> a git worktree or a fresh clone would use variable defaults and destroy the log sinks and
> replace the node pool. `apply -target=...` bypasses the guard entirely, and `destroy` does too
> (deliberately). If you keep values elsewhere, pass `-var-file=... -var require_tfvars=false`.

> **Which state a run writes to** is fixed by `terraform init -backend-config=<env>.tfbackend`,
> independently of the values in place. Apply one environment's project, region and domains into
> another's state and the plan will not look wrong. `scripts/lib/env.sh` derives both from the
> same `DEPLOY_ENV` so they cannot disagree, and a terraform `precondition` compares the
> initialized state bucket against the one `${config_profile}.tfbackend` names as a backstop for
> a bare `terraform apply`.

If `manage_iam` is `false` in your tfvars, grant the node pool service account access to Artifact Registry so it can pull images:

```bash
NODE_SA=$(gcloud container node-pools describe $(terraform output -raw cluster_name)-pool \
  --cluster=$(terraform output -raw cluster_name) \
  --zone=$(terraform output -raw zone) \
  --project=$(terraform output -raw project_id) \
  --format='value(config.serviceAccount)')
gcloud projects add-iam-policy-binding $(terraform output -raw project_id) \
  --member="serviceAccount:${NODE_SA}" \
  --role="roles/artifactregistry.reader"
```

Terraform can create a **second** node pool, `<cluster_name>-sandbox-pool` — one pinned
`e2-standard-2` running gVisor (GKE Sandbox) for the code-execution sandbox. It is **off by
default** (`sandbox_pool_enabled = false`), because `scripts/deploy.sh` runs
`terraform apply -auto-approve` on every full deploy: terraform changes here are *not* opt-in,
so a pool gated on nothing would appear on a routine deploy nobody asked for.

When you set `sandbox_pool_enabled = true`, `sandbox_node_service_account` becomes **required**
in every mode, including `manage_iam = false`. The variable carries `default = ""` only so
terraform does not stop to prompt; `""` fails the resource's precondition. The SA must be in
this project, must not be `genetics-suite`, and must not equal `node_service_account` (the
primary pool's SA — that pool grants the `cloud-platform` scope, so sharing it puts the whole
suite's credential on the node running untrusted code). Those are **format and identity checks
only**: terraform does not create the SA and does not verify what roles it holds, so the recipe
below is the only thing bounding them. Create it before enabling the pool:

```bash
PROJECT=$(terraform output -raw project_id)
gcloud iam service-accounts create finngenie-sandbox-node --project="$PROJECT"
SA="finngenie-sandbox-node@${PROJECT}.iam.gserviceaccount.com"
for ROLE in roles/logging.logWriter roles/monitoring.metricWriter roles/monitoring.viewer \
            roles/stackdriver.resourceMetadata.writer roles/artifactregistry.reader; do
  gcloud projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:${SA}" --role="$ROLE"
done
```

Note this pool is created with `workload_metadata_config { mode = "GKE_METADATA" }`
unconditionally, which is why `google_container_cluster.primary`'s `workload_identity_config`
is also unconditional — GKE rejects the former without the latter **at apply, not at plan**.
See "The sandbox pool" in `docs/project-spec.md` before changing either.

**One step the flag does not do for you**, hit on the first `daly-staging` bring-up: **the pool
comes up with zero nodes.** It is declared `min == max == 1` with no `initial_node_count`, so GKE
creates it empty and the autoscaler never scales it to its own minimum — nothing is pending on it,
because `scripts/deploy.sh` refuses to apply `sandbox.yaml` until a node carries
`workload=sandbox`. Break the deadlock once:

```bash
gcloud container clusters resize "$CLUSTER" \
  --node-pool="${CLUSTER}-sandbox-pool" --num-nodes=1 --zone="$ZONE"
```

> **What the next apply does whether or not you enable the pool.** `workload_identity_config`
> on the cluster is unconditional now, and the target cluster currently has an **empty**
> `workloadPool` (verified with `gcloud container clusters list` on the two `daly-finngenie`
> clusters — the `phewas-development` cluster 403s from this checkout, so its `workloadPool`
> is not observable here) because `manage_iam = false`.
> So the next apply **enables Workload Identity on whichever cluster the deploy targets**
> (two of the three are production — see `docs/environments.md`) — an in-place update, very
> likely inert (no pool is in `GKE_METADATA` mode and no KSA has a WI binding), but it reaches
> production without anyone opting into it. Two consequences worth knowing before you run it:
> `terraform.tfvars` is gitignored and lives only in the **main checkout**, so adding
> `sandbox_pool_enabled` / `sandbox_node_service_account` there is a manual step this repo cannot
> make for you; and `scripts/deploy.sh` applies terraform on every full deploy, so
> `SKIP_TERRAFORM=true` is the escape hatch if you want manifests only.
>
> **Known risk, recorded not fixed:** once WI is on, the primary pool has no explicit
> `workload_metadata_config` under `manage_iam = false`. If that pool is ever *recreated*
> (`terraform/main.tf` already warns pool replacement is a live hazard), its metadata mode would
> come from GKE's cluster-derived default rather than the `GCE_METADATA` all 8 workloads depend
> on. Whether to pin the primary pool explicitly is tracked separately; nothing here changes its
> behaviour.

Configure kubectl to connect to the new cluster:

```bash
eval "$(terraform output -raw kubectl_command)"
```

Install kubectl credential plugin - e.g.:

```bash
sudo apt-get update && sudo apt-get install -y apt-transport-https ca-certificates gnupg curl
curl https://packages.cloud.google.com/apt/doc/apt-key.gpg | sudo gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg
echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" | sudo tee /etc/apt/sources.list.d/google-cloud-sdk.list
sudo apt-get update && sudo apt-get install -y google-cloud-cli-gke-gcloud-auth-plugin
```

Go back to root dir:

```bash
cd ..
```

### 2. Set up OAuth credentials

Create Google OAuth credentials for the Keycloak broker, which is on by default (oauth2-proxy
talks to Keycloak, and the Google client belongs to Keycloak):

1. Go to [APIs & Services > Credentials](https://console.cloud.google.com/apis/credentials?project=$GCP_PROJECT)
2. Create an **OAuth client ID** (Web application). This needs the
   `clientauthconfig.clients.create` permission, which `roles/oauthconfig.editor` (OAuth
   Config Editor) carries, and it can only be done in the console.
3. Add authorized JavaScript origin(s): `https://your-domain.example.com`
4. Add authorized redirect URI(s): `https://your-domain.example.com/auth/realms/genetics/broker/google/endpoint`

Put its id and secret in `.env` as `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`; `deploy.sh` renders
them into the realm import. Under the `ENABLE_KEYCLOAK=false` rollback oauth2-proxy uses the Google
client directly, and the redirect URI is `https://your-domain.example.com/oauth2/callback`. See
[docs/keycloak-apple-signin.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/keycloak-apple-signin.md).

MCP clients (Claude Code, claude.ai, Cursor) need no client set up here: they discover Keycloak
from `/mcp` and register themselves anonymously; how that is bounded is in
[docs/project-spec.md](docs/project-spec.md) ("MCP OAuth"), and confidential apps are
registered by hand ([docs/mcp-oauth-onboarding.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/mcp-oauth-onboarding.md)).

### 3. Create secrets

`create-secrets.sh` creates `genetics-secrets` (chat-backend API keys) and
`oauth2-proxy-secrets` (the OAuth client creds + session cookie secret), plus `keycloak-secrets`
(DB + bootstrap admin passwords, generated) unless `ENABLE_KEYCLOAK=false`. With the broker on,
`OAUTH2_PROXY_CLIENT_ID` is the realm's `oauth2-proxy` client and `OAUTH2_PROXY_CLIENT_SECRET` a
value you generate; `deploy.sh` renders the same secret into the realm import and refuses to run
if `.env` lacks it. Set the relevant env vars, then run it once:
```bash
export DEPLOY_ENV=daly-staging            # which deployment. Selects terraform.tfvars.<env>,
                                          # .env.<env>, and the only kubectl context this
                                          # script will write to. Omit it ONLY on a
                                          # single-deployment instance that still keeps a bare
                                          # terraform/terraform.tfvars — otherwise the script
                                          # stops in resolve_deploy_env before touching anything.
export ANTHROPIC_API_KEY="sk-ant-..."
export OPENAI_API_KEY="sk-..."           # optional
export TAVILY_API_KEY="tvly-..."         # optional
export PERPLEXITY_API_KEY="pplx-..."     # optional
export ALPHAGENOME_API_KEY="..."         # optional; withheld unless alphagenome_enabled = true
                                         # in this deployment's tfvars too (see below)
export COHERE_API_KEY="..."              # optional, for rag-service embeddings (required when ENABLE_RAG=true)
export ADMIN_USERS="a@example.com,b@example.com"  # optional, emails allowed on the chat admin page
export SLACK_WEBHOOK_URL="https://hooks.slack.com/services/..."  # optional, for the monitor CronJob
export EXTERNAL_MCP_SERVERS="https://..."  # optional, external MCP servers proxied by chat-backend
                                         # (entry syntax: docs/chat-tool-reference.md § 6)
export C3PO_MCP_OAUTH='{"token_endpoint":...}'  # optional, the C3PO operator login's JSON
export DEPMAP_MCP_OAUTH='{"token_endpoint":...}'  # optional, the same for DepMap (daly only)
# INTERNAL_API_SECRET for results API is auto-generated if not set
# SANDBOX_TOKEN_SIGNING_KEY (signs the per-execution sandbox tokens) is auto-generated too
# GATEWAY_IDENTITY_SECRET (auth-gateway -> chat-backend provenance, gates code execution) is
# auto-generated too; it must stay DIFFERENT from INTERNAL_API_SECRET
# MCP_API_KEY (bearer token mcp-server requires for its sse/streamable-http transports; it
# refuses to start without one) is auto-generated too if not set; export it yourself
# (comma-separated for multiple keys) to pin a specific value instead

# oauth2-proxy credentials: with the broker on, the realm's client and a secret you generate
# once (e.g. openssl rand -base64 32) and also keep in .env, which deploy.sh renders into the
# realm; under ENABLE_KEYCLOAK=false, the Google client from step 2. Only needed on first
# install — afterwards they're reused from the cluster if unset.
export OAUTH2_PROXY_CLIENT_ID='oauth2-proxy'
export OAUTH2_PROXY_CLIENT_SECRET='YOUR_GENERATED_SECRET'   # the value in .env
# OAUTH2_PROXY_COOKIE_SECRET is generated on first install and reused thereafter (never rotated).

./scripts/create-secrets.sh
```

**Before it touches the cluster, `create-secrets.sh` refuses a context that is not the one
`DEPLOY_ENV` names.** It is the same guard `rollout.sh` has and the same implementation
(`scripts/lib/env.sh`): the deployment **states** its cluster in a mandatory `kube_context` line in
its own tfvars, and the script stops unless `kubectl config current-context` is exactly that string.
The rule for the tfvars line, and the reasoning behind it, is in
[Updating Services](#updating-services) — it applies verbatim here.

This script has the worse blast radius of the two. It rewrites `genetics-secrets`, and rotating
`internal-api-secret` against a cluster you did not mean breaks every pod running there; the daly
production context differs from staging's by a trailing `-staging` alone, and both production
clusters are named `finngenie`. It used to print the current context one line above writing, which
is not a guard.

All seven of its `kubectl` invocations then run pinned to the verified context
(`kubectl --context "${ACTING_CONTEXT}"`), so neither a `kubectl config use-context` from another
terminal nor a later-sourced shell can retarget them between the check and the write. That
matters here in a way it does not in `rollout.sh`: this script sources `.env.<env>` immediately
after the guard, and while the pins read an ordinary variable a single line in that file
redirected all three Secret writes to another cluster behind an accurate success line.

Freezing the verdict stops that file **rewriting** the pin. It does not stop that file changing
what the pin **means** — a `PATH=` line putting a different `kubectl` first, or a `KUBECONFIG=`
line resolving the same context *name* through a different file, both let the pin expand faithfully
and then be reinterpreted. So after sourcing `.env.<env>` and before the first cluster contact, the
script **asks `kubectl config current-context` a second time** and refuses unless it still equals
the frozen context, naming `.env.<env>` as the only thing that ran in between. Treat that as an
**accident detector, not a security boundary**: it catches the `PATH=` and `KUBECONFIG=` cases,
and it does *not* catch a `kubectl()` shell function defined in that file, which answers the
re-check too. Its only cost on a normal run is one extra `kubectl config current-context`.
`rollout.sh` does not have it, and does not need it — it never sources `.env`.

The context is frozen; the **namespace is not** — `NAMESPACE` remains settable from the environment
and from `.env`, deliberately, so "right cluster" is guaranteed and "right namespace" is taken on
trust. For a deliberately off-target run, pass `--context <ctx>`;
as in `rollout.sh` it is a **flag and not an environment variable**, it must name the context
kubectl is actually on, and it says so loudly when that context is not the one `DEPLOY_ENV`
expects. `create-secrets.sh` takes no positional arguments, so anything else on the command line
is an error rather than something it ignores.

```bash
kubectl config use-context gke_daly-finngenie_us-central1-a_finngenie-staging   # the normal fix
./scripts/create-secrets.sh --context <the-cluster-you-mean>                    # deliberate
```

> **Run it from the main checkout.** Its context guard compares against the `kube_context` in
> the tfvars `DEPLOY_ENV` selects, and those are gitignored and live only there. From a git
> worktree `resolve_deploy_env` refuses with exit 1 rather than guessing.

### 4. Build and push Docker images

Authenticate docker:

```bash
gcloud auth configure-docker ${GCP_REGION}-docker.pkg.dev
```

Build and push images:

```bash
./scripts/build-all.sh
```

`build-all.sh` builds the `sandbox` image for every deployment, whether or not the deployment
runs it, and a failed image build aborts the script. An explicit `ENABLE_SANDBOX=false`, in
the environment or in `.env.<env>`, skips that one image; `deploy.sh` reads the same variable
and then does not apply the sandbox manifest.

#### Layer cache

Both build scripts pass `--cache-from ${REGISTRY}/<image>:latest` and
`--build-arg BUILDKIT_INLINE_CACHE=1` (`set_build_cache_args` in `scripts/lib/env.sh`), so a
build reuses layers from the last pushed image instead of rebuilding them, and each push
carries the cache metadata the next build imports. A `:latest` that does not exist yet, or a
registry the host cannot reach, is not an error — BuildKit reports the failed import as a build
step and builds anyway. Two limits:

- **Inline cache records the final stage only.** The docker driver exports no other cache type,
  so the *builder* stages of the multi-stage images — the browser, its bff, the sandbox — still
  rebuild on a host with a cold local cache. This stops being true only if the builds move to a
  `docker-container` buildx driver, which can export `type=registry`.
- **Local cache retention is per-host daemon state that no clone carries.** BuildKit's default
  GC reserves a fraction of the filesystem and prunes down to it whenever free disk is under its
  minimum, so on a full build host the reserved floor can be smaller than one `build-all` run's
  cache and every build starts cold. Set it in `/etc/docker/daemon.json` under
  `builder.gc.policy`, restart docker **with no build in flight**, and read the policy actually
  in force from `docker buildx inspect default` — the daemon silently ignores a `builder.gc`
  shape it does not accept, and `dockerd --validate` passes on some it then refuses to start
  with. Size the reserved space above one full build's cache (`docker buildx du`) and the
  minimum free space above what a build needs on that disk (`df -h /`); re-check both if cache
  misses come back.

### 5. Wire up git hooks (once per clone)

```bash
./scripts/install-git-hooks.sh
```

The hook files under `.beads/hooks/` are tracked, but `core.hooksPath` — the local
git config that points git at them — is not, so a fresh clone runs **no** hooks:
no `check-doc-drift.sh` warning on commits, no lint gate and no beads export,
silently. This script sets it and repairs either managed block if it has gone
missing; it is idempotent and safe to re-run, and works from a worktree. `deploy.sh`
and `build-all.sh` run it with `--check` and warn (never block) if it was skipped.

`core.hooksPath` is shared across worktrees, so this one run also covers every
worktree, existing and future — there is nothing to run inside a new one.

Two checks then run on every commit, and they differ in what they do to it:

| check | on a finding |
|---|---|
| `scripts/check-doc-drift.sh` | warns, commit proceeds |
| `scripts/lint-staged.sh` (ruff, staged Python only) | **blocks the commit** |

Both scripts, and `install-git-hooks.sh` itself, are kept as one copy: this repo holds the
source and `scripts/vendor.py` writes the copies named in `configs/vendored.yaml` into the
siblings that take them, so a fix is made here, vendored, and committed on both sides.
genetics-results-browser's `lint-staged.sh` is its own eslint gate rather than a copy, and
genetics-results-munge takes only the doc-drift mechanism. What stays per repo is each `check-doc-drift.sh`'s own rules — the mechanism
they source, `scripts/doc-drift-lib.sh`, is the vendored part — and whether the lint gate
also runs `ruff format --check`, which a repo opts into by tracking a `.ruff-format-gate`
file at its root, as genetics-mcp-server does.

The lint gate reports only on files the commit touches, so pre-existing findings
elsewhere never stand in your way; `scripts/lint-staged.sh --all` runs the repo-wide
check. It looks for ruff in this checkout's `.venv`, then the main checkout's, then
`PATH`, then `uvx` — and **fails the commit** if it finds none, rather than passing it
unchecked. `git commit --no-verify` is the deliberate bypass.

### Working from a git worktree

```bash
./scripts/check-worktree-paths.sh
```

Two things resolve to the **main checkout** even when you run them from a worktree,
and they degrade silently rather than erroring: `terraform.tfvars` (gitignored, main
checkout only) and `core.hooksPath`. Bead state is safe either way: the shared Dolt
database is authoritative and is what the private `-beads` remote syncs; nothing under
`.beads/` is tracked here.

`sync-datasets.sh` used to be a fourth case, but it now resolves the sibling repos from
the git common dir, so it works from a worktree and fails loudly when it cannot resolve
them — `check-worktree-paths.sh` no longer reports it. It writes into the siblings' **main
checkouts** by default and into `<sibling>/.claude/worktrees/<name>` under `--tree worktree`,
always copying its own tree's canonical file; `scripts/dev-stack.sh up` invokes it for the
tree it is starting, which is the only thing that keeps those gitignored copies from going
stale.

To **run** the suite from a worktree rather than build from it, use `scripts/dev-stack.sh`
(below): the local dev servers otherwise keep serving the main checkouts on `master` while
you edit a branch, and the config that makes them work — `genetics-mcp-server/.env`, the
browser's `.env.local` — is gitignored and exists only in the main checkout.

This script reports only the paths that actually diverge; it is silent in the main
checkout. `deploy.sh`, `build-all.sh` and `build.sh` run it with `--check`, warn, and
never block — a single-service build falls back to `APP_NAME=FinnGenie` from a worktree
just like a full build does, so it gets the same warning.
See `docs/project-spec.md`, "Worktree path resolution".

### 6. Deploy

```bash
./scripts/deploy.sh
```

This applies any terraform changes, configures kubectl, and deploys all k8s manifests. Use it for both the initial deployment and subsequent updates.

> **Note:** The k8s YAMLs use variable placeholders (`${REGISTRY}`, `${GCP_PROJECT}`, etc.) — `deploy.sh` substitutes these automatically from terraform output. Do not `kubectl apply -f` the YAMLs directly; always use `deploy.sh` or `rollout.sh`.

> **Note:** the worked examples in `configs/datasets.yaml` are chat-backend's system prompt as much as
> the sandbox's schema docs, so one the sandbox's scan cap refuses teaches the model a query
> that fails. `scripts/check-example-scans.py` is the guard: once `deploy.sh` knows the project
> and dataset it dry-runs every example of the views the deployment's profile serves
> (`--profile`) on live BigQuery against the cap and holds each view's
> declared partition/clustering layout to its base table, aborting the deploy on a failure and
> only warning when it cannot run (no `bq`, no credentials). The cap is checked against
> BigQuery's partition-pruned estimate, so a literal predicate on the partition column is the
> one thing that gets a large-view example under it — run the script by hand against
> production before committing a new example.

> **Note:** the substitution is over the **whole document**, not over selected fields —
> `deploy.sh` pipes each file in `k8s/configs/`, `k8s/deployments/` and `k8s/cronjobs/` through
> `envsubst '<whitelist>'` in full. A whitelisted name spelled `${...}` in a *comment* is
> therefore substituted too, and two of the values (`LEGACY_REDIRECT`, `KEYCLOAK_SERVER`) are
> multi-line nginx fragments, so such an expansion breaks out of the `#` and the render stops
> being valid YAML. `scripts/test-manifest-render.py` is the guard: it is the first thing
> `deploy.sh` runs — before terraform, before kubectl, so a refusal costs nothing and cannot
> strand a half-finished deploy — and it aborts the deploy when a manifest would misrender.
> Names deploy.sh deliberately leaves out of the whitelist (`${INTERNAL_API_SECRET}`,
> `${GATEWAY_IDENTITY_SECRET}`, which a later initContainer renders from a Secret) and nginx's
> own `$host`/`$scheme` are asserted to survive verbatim rather than flagged. The same harness
> holds every one of `deploy.sh`'s `envsubst` whitelists to the files that call renders, both
> ways: a whitelisted name no governed file spells substitutes nothing and rots unnoticed, and a
> placeholder missing from its own directory's whitelist reaches the cluster as literal text. It catches the
> comment form and structural breakage, not every possible mangling — a multi-line fragment
> expanded into a scalar position still parses as YAML and is not flagged.

### Multiple domains

There is no checked-in `ingress.yaml` or `managed-certs.yaml` — `deploy.sh` generates both from the
terraform `domains` list, emitting one `ManagedCertificate` (`managed-cert`) covering every domain as
a SAN and one Ingress host rule per domain, all pointing at `auth-gateway`. So serving several
hostnames only means listing them in the deployment's tfvars and redeploying:

```hcl
domains = ["primary.example.com", "secondary.example.com"]
```

```bash
./scripts/deploy.sh
```

The first entry is the primary domain (terraform output `domain`). The oauth2-proxy callback, the
Keycloak `/auth` path and the MCP resource URL are built on the *canonical* web host — the primary
domain, or `redirect_to_host` when a legacy-hostname redirect is configured (see below). A managed
cert only goes `Active` once
every domain's DNS A record already resolves to the ingress static IP, so create the DNS records
first and expect 15–60 min of provisioning:

```bash
kubectl describe managedcertificate managed-cert -n genetics
```

To 301-redirect an old hostname to a new one (keeping the old one in `domains` so its cert stays
valid), set `redirect_from_host`/`redirect_to_host`. `/mcp` is exempt and stays served on the old
host too: MCP clients POST it with a bearer token and cannot follow a 301. See [docs/genegenie-migration.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/genegenie-migration.md).

## Updating Services

```bash
# build new images
./scripts/build-all.sh

# roll out one service
./scripts/rollout.sh results-api 20260305.abc1234
```

To tell people with the app open that an update is under way, turn the notice on a couple of
minutes before and off when done:

```bash
./scripts/ui-notice.sh on      # "<app name> is being updated. ..."
./scripts/ui-notice.sh off
```

It has the same cluster guard as `rollout.sh`, and no deploy script runs it for you.

`rollout.sh` knows ten services — `frontend`, `bff`, `results-api`, `chat-backend`,
`mcp-server`, `db-api`, `rag-service`, `sandbox`, `keycloak`, `url-fetcher` — and only swaps
container images, so ConfigMap-driven pods (auth-gateway) and the CronJobs still need
`deploy.sh`. `monitor` is
deliberately not in that list, for the only reason that actually discriminates: it is a CronJob,
not a Deployment, so `kubectl set image deployment/monitor` cannot address it. A service with no
Deployment on the current context gets a "Not deployed" message and exit 1 — the ordinary case
for `sandbox` and `keycloak`, which are applied only when their gates are on; `url-fetcher` is
ungated, so it is always there to roll. A query that
*failed* rather than answered (no context, expired credentials, unreachable API server) is
reported as "could not ask", with kubectl's own error, instead of as a missing service.

**Before it touches the cluster, `rollout.sh` refuses a context that is not the one `DEPLOY_ENV`
names.** The expected context is not inferred from anything — the deployment **states** it, in one
line of its own tfvars:

```hcl
kube_context = "gke_daly-finngenie_us-central1-a_finngenie-staging"
```

The script reads that single key, compares it with `kubectl config current-context`, and stops if
they differ. It does **not** switch your context the way `deploy.sh` does; `deploy.sh` owns the
whole run, while silently retargeting the shell of a single-service tool is its own hazard, so
this one stops and prints the `kubectl config use-context` to run. This exists because two of the
three deployments are production, both production clusters are named `finngenie` (only the project
distinguishes them, and one of those projects is called `phewas-development`), and the daly
production context differs from staging's by a trailing `-staging` alone.

The three cluster-contacting `kubectl` calls then run pinned to the context it verified
(`kubectl --context ...`), so a `kubectl config use-context` from another terminal cannot retarget
them between the check and the call.

The guard is not `rollout.sh`'s alone. It lives in `scripts/lib/env.sh`, and `create-secrets.sh`
calls the same code — one implementation rather than two that could drift, since the two scripts
mutate the same clusters with different blast radii. Everything below about the `kube_context` line
and the `--context` flag is true of both.

**`kube_context` is mandatory and there is no fallback.** It is stated rather than derived from
`project_id`/`zone`/`cluster_name` because every attempt to derive it by matching text in the HCL
broke in a new way, and each break degraded in the same direction: a key that reads as *absent*
falls back to terraform's defaults, and `zone = europe-west1-b` with `cluster_name = finngenie`
name a **production** cluster in *both* projects.

So the reader infers nothing, and it does not model HCL either — that was the second half of the
same lesson. The rule is an occurrence count: the token `kube_context` must appear **exactly once
in the whole file**, comments and strings included, and that one line must be a column-0
`kube_context = "..."` with a plain quoted value (a trailing `#` comment is fine). One stateless
precondition sits in front of that: a tfvars containing `/*` **anywhere** is refused outright, since
a block comment is the only form that can present a commented-out key as the file's one legal line —
`#` and `//` comments need no change, and a `/*` block has to be removed or converted. Anything else
is a refusal naming the file and the line. This is deliberately **stricter than HCL** — a file that
mentions the key in a comment *and* sets it is refused, one obvious edit that the message names —
and in exchange no heredoc, block comment or string can change what the reader returns, because
nothing is being interpreted. A refusal costs one line in a tfvars; a wrong derivation costs a
production cluster.

> ⚠️ **Every checkout must add this key once.** `terraform/terraform.tfvars*` is **gitignored**
> (only `terraform.tfvars.example` is tracked), so the key does not travel with the repo:
> `rollout.sh` **and `create-secrets.sh`** refuse in any checkout that has not added it, including
> the production checkout, until someone pastes the line in — so an unconfigured checkout can
> neither roll out a service nor write its Secrets. That is the intended fail-closed behaviour rather than a
> regression — the script would otherwise have to guess which of two identically-named production
> clusters it was pointed at. `terraform/variables.tf` declares `variable "kube_context"` so that
> `terraform plan` does not emit a *"Value for undeclared variable"* warning (measured on Terraform
> v1.14.8: an undeclared key in a `-var-file` is a **warning**, not an error); no resource reads it.

For a deliberately off-target rollout, pass `--context <ctx>`. It is a **flag and not an
environment variable** on purpose: an `export` outlives the invocation it was typed for and
silently re-authorises every later one from the same shell, which is exactly how a staging image
once reached a production cluster. The flag must name the context kubectl is actually on, and
when that context also differs from the one `DEPLOY_ENV` expects, the acceptance says so loudly.

```bash
kubectl config use-context gke_daly-finngenie_us-central1-a_finngenie-staging   # the normal fix
./scripts/rollout.sh --context <the-cluster-you-mean> bff                       # deliberate
```

### Deploying the trusted-proxy marker

**Roll out `bff` before `results-api`, and never both in the same `deploy.sh`.** results-api
only honours `X-Goog-Authenticated-User-Email` from a caller that also presents
`INTERNAL_API_SECRET`, and it is the BFF that attaches that bearer.

```bash
./scripts/build.sh bff && ./scripts/rollout.sh bff            # 1. must land first
./scripts/build.sh results-api && ./scripts/rollout.sh results-api  # 2. only once bff is Running
```

- **bff new, results-api old** — safe, and safe to sit in indefinitely: the old API accepts the
  bearer as an internal service call, and the usage log still names the real user.
- **results-api new, bff old** — **every browser request 401s.** This is the order to avoid.
- Rolling back reverses it: results-api first, then bff.

`deploy.sh` restarts everything at once and gives no ordering, so use `rollout.sh` for the bff
step first. Details and the full state table are in `docs/project-spec.md`, "Ordered rollout:
the trusted-proxy marker".

The same rule reaches chat-backend — auth-gateway first:

```bash
./scripts/deploy.sh                                                    # 1. gateway ConfigMap
./scripts/build.sh chat-backend && ./scripts/rollout.sh chat-backend   # 2. after
```

- **auth-gateway new, chat-backend old** — safe, and safe to sit in: the gateway carries the
  marker on its own `X-Internal-Auth` header, which the old chat-backend does not recognise, so
  it behaves exactly as it did before. The fix simply is not in force yet.
- Both headers the gateway adds here (`X-Internal-Auth` and, since
  `genetics-results-suite-4h6.84`, `X-Gateway-Auth` carrying the separate
  `gateway-identity-secret`) behave that way. A **new chat-backend ahead of the gateway** loses
  only code execution — `run_analysis` refuses while chat itself keeps working — and both
  Deployments mount `gateway-identity-secret` non-optionally, so `create-secrets.sh` (or the
  `kubectl patch` `deploy.sh` prints) must run before either manifest is applied.
- **chat-backend new, auth-gateway old** — every browser chat request 401s. This is the order to
  avoid.
- Rolling back reverses it: chat-backend first, then auth-gateway; the state in between is the
  safe one, so a half-finished rollback costs nothing.

auth-gateway is ConfigMap-driven, so it needs `deploy.sh`; `rollout.sh` only swaps images. Full
state table in `docs/project-spec.md`, "Ordered rollout: the trusted-proxy marker (auth-gateway
before chat-backend)".

Rolling out `chat-backend` can block for up to ~5 minutes: it waits for any in-flight chat
stream to finish rather than cutting it off mid-answer. See "chat-backend shutdown and stream
draining" in `docs/project-spec.md`.

`build-all.sh` also builds the local `monitor`, `keycloak` and `sandbox` contexts.
`./scripts/build.sh sandbox` builds the sandbox alone. The sandbox image (distroless, no
shell, no pip, uid 65532) runs model-authored Python and pip-installs the genetics SDK
from genetics-mcp-server at build time, pruned to the SDK's import closure; **it is skipped
by `build-all.sh`, with a loud message, while that repo has no
`src/genetics_mcp_server/sdk/`** — which is the case on `master` today. Both build scripts
first run `./scripts/gen-sandbox-docs.py`, which regenerates the on-demand schema markdown
(`sandbox/schema/`, one file per BigQuery view in `configs/datasets.yaml`) and the SDK
signature stubs (`sandbox/stubs/`) the image carries at `/genetics/schema` (filtered for the
deployment's `config_profile`, so a view gated off it ships no doc) and `/genetics/sdk`, and then `./scripts/test-sandbox-docs.py`, which checks the committed
copies are current, that every view and column reaches a file **with its BigQuery type**,
that the stubs cover exactly the SDK's exported surface, and that every bare name a stub
signature defaults to is defined in that same stub — the generator resolves such a default
to its literal and refuses one it cannot, so a reader is never sent looking for a value the
image does not carry. `build.sh sandbox` fails on
a non-zero exit; `build-all.sh` folds it into the same skip branch as the generator.
Exit 1 = a property broke, 2 = the harness could not run (no SDK source). Run either script
by hand with no `--sdk-src` and it resolves `GENETICS_SDK_SRC`, then `MCP_SERVER_DIR`, then the
live sibling genetics-mcp-server checkout, and prints which one it used — it never falls back to
the gitignored `sandbox/.sdk-src`, which only exists after an *interrupted* build and would
silently regenerate the shipped stubs from an old SDK.
The build still fails while `sandbox/schema/` and `sandbox/stubs/` hold placeholders.

Both scripts also stage the gene-set bundle the image serves at `/genetics/genesets`
(`stage_gene_sets` in `scripts/lib/env.sh`): `./scripts/stage-gene-sets.py fetch` with the
profile from the deployment tfvars' `config_profile` fetches and verifies the release pinned in
`configs/datasets.yaml` into `sandbox/.genesets-src/`, and the image's builder stage
licence-filters it and asserts the result (`sandbox/build-checks.py`). Only daly's bucket is
known; any other profile needs `GENE_SETS_BUCKET` (e.g. in `.env.<DEPLOY_ENV>`), and
`GENE_SETS_SOURCE_DIR` reads a local copy of the release instead of GCS. `build.sh sandbox`
fails on a non-zero exit; `build-all.sh` skips the sandbox the same way as above.

`./scripts/run-sandbox-local.sh` builds that same image and runs it in a **plain Docker
container** on the developer machine — no cluster, no credentials, nothing pushed — with the
supervisor passed as the container's command, `--read-only`, `--cap-drop ALL`, uid 65532 and a
writable `/scratch`. It publishes `127.0.0.1:8081` (the container port stays 8080; the local
db-api already holds 8080 on the host) and prints, on every start, the list of controls that
have **no** local form: gVisor, the NetworkPolicy, the kubelet pid limit, the exact seccomp
profile, `emptyDir` `sizeLimit` eviction, `ephemeral-storage` requests/limits, the Deployment's
restart behaviour and DNS — including the one that changes how limits must be sized, that the
local `/scratch` tmpfs is charged to the container's memory cgroup while the pod's disk-backed
`emptyDir` is charged to `ephemeral-storage` instead. `--test` then runs
`python3 scripts/test-supervisor.py --container http://127.0.0.1:8081 --container-name NAME`
against it (the name is what lets the audit-stream group read the container's stdout);
`--stop` removes it. Its gene-set bundle is genetics-mcp-server's `tests/fixtures/genesets`
fixture, never GCS: the script rewrites the fixture's manifest to the release
`configs/datasets.yaml` pins, fetches it with `stage-gene-sets.py fetch --source-dir`, and builds
with `GENESETS_PROFILE` (default `daly`) and `GENESETS_ALLOW_FIXTURE=1` — the only build that
passes it. See "Running the sandbox locally" in `docs/project-spec.md`.

The Deployment is `k8s/deployments/sandbox.yaml`. The image ships no `CMD` and its ENTRYPOINT is
the bare interpreter, so the manifest supplies the supervisor itself —
`args: ["/genetics/supervisor.py"]` on the sandbox container. It is applied only when
`ENABLE_SANDBOX=true`, which `scripts/deploy.sh` derives from `sandbox_pool_enabled` in
`terraform.tfvars`, and a preflight in deploy.sh — before the first `kubectl apply` of the run, so
a refusal cannot strand a half-finished deploy — refuses that apply on three preconditions: no
node carries `workload=sandbox` (the pod would be Pending forever); the sandbox **container**
declares neither `command:` nor `args:` (it would schedule and CrashLoopBackOff while the deploy
printed success — the manifest is parsed with PyYAML and the question is scoped to the container
named `sandbox` in the Deployment named `sandbox`, so no initContainer, sidecar, other document or
nested probe `exec.command` can clear it, reformatting cannot trip it, and a file that cannot be
parsed fails closed); or `${REGISTRY}/sandbox:${TAG}` is definitely not in Artifact Registry —
`gcloud` being absent, unauthenticated or unauthorised warns and proceeds instead, naming which
of those it was, because not being able to ask is not evidence the image is missing. That last one exists because `scripts/build-all.sh` skips the sandbox image
non-fatally when the mcp-server branch has no SDK or the generated schema docs fail to verify —
which would otherwise deploy a Deployment pointing at a tag nobody pushed. `build-all.sh` no
longer claims "All images built and pushed." after such a skip, and exits non-zero when the
tfvars actually enables the sandbox. Once applied, `sandbox` is restarted and waited on **last**
in the deploy's rollout list, because `strategy: Recreate` makes that restart a brief outage of
code execution. To update it on its own: `./scripts/rollout.sh sandbox <tag>` (it kills any
in-flight execution and leaves no sandbox for up to ~130 s; the 300 s rollout-status timeout
covers that, and it prints a "Not deployed" message rather than a raw `kubectl` error when the
gate has never been on). See "The sandbox Deployment" in `docs/project-spec.md` and
[docs/code-execution-security.md](docs/code-execution-security.md).

## Running the suite locally

Everything above deploys. To run the services from source on one machine — results-api
`:2000`, frontend `:3000`, chat-backend `:4000`, BFF `:5001`, db-api `:8080` and the
standalone mcp-server `:8082`, out of four repos —
see [docs/local-dev-vm.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/local-dev-vm.md) for the from-scratch setup and
`scripts/dev-stack.sh` to drive them:

```bash
./scripts/dev-stack.sh up                 # all of them from the worktree trees
./scripts/dev-stack.sh up --tree main     # all of them from the main checkouts
./scripts/dev-stack.sh status             # port, health, and which tree each pid is serving
./scripts/dev-stack.sh down
```

Both trees use the same ports, so `up` frees each port first and one tree serves at a
time; switching back is `down` then `up --tree main`. A port is only freed when its holder
is this suite's — checked against `/proc/<pid>/cwd` and the command line — so an unrelated
app on `:3000` or `:8080` is reported and left alone (`--force` overrides) rather than
killed. db-api reads `genetics_results`, production data, from either tree unless
`--dataset` names another. Nothing in this script touches the cluster. See "Running the local dev stack" in
`docs/project-spec.md`.

### Per-repo development setup (once per clone)

The lint gate and the doc-drift check are wired the same way in all five repos, and
neither runs until `core.hooksPath` is set — local git config that no clone carries, so
a fresh clone has the tracked hook files and no hooks running. Run this **in each repo**:

```bash
./scripts/install-git-hooks.sh
```

It is idempotent, works from a worktree, and because `core.hooksPath` is shared across
worktrees, one run per repo also covers every worktree of it, existing and future. After
it, a commit whose staged files the linter rejects is refused; `git commit --no-verify`
is the bypass. `deploy.sh` and `build-all.sh` run it with `--check` and warn when a
checkout is unwired.

The gate finds ruff without a local install (it falls back to the main checkout's
`.venv`, then `PATH`, then `uvx`), but the repos that ship a dev extra should have it
installed so the pinned version is the one that runs:

```bash
cd ../genetics-results-api     && uv pip install -r pyproject.toml --extra dev
cd ../genetics-mcp-server      && uv sync --extra dev
cd ../genetics-results-db      && uv pip install -r pyproject.toml --extra dev
cd ../genetics-results-browser && npm install
```

**Not `uv pip install -e '.[dev]'` for results-api or results-db.** Neither declares a
`[build-system]`, so the build falls back to setuptools, whose flat-layout discovery
ignores `docs/`, `scripts/` and `tests/` but **not** `configs/` — so the editable install
fails with "Multiple top-level packages discovered" in any checkout where
`sync-datasets.sh` has run, which is every working one. (It appears to succeed in a fresh
worktree only because `configs/` is gitignored and therefore not there yet.) Nothing is
lost by not installing either project: results-db's `api` is reached through `sys.path`,
and results-api is run from its repo root.

The browser needs a real `npm install` **per worktree**: eslint resolves the plugins named
in `eslint.config.mjs` relative to that config, so the main checkout's `node_modules`
cannot stand in for it.

### Running the sibling repos' tests

```bash
./scripts/check-siblings.sh          # every sibling's own test lane, one report
./scripts/check-duplication.py       # the N-copy count across all six repos
```

There is no CI, so `check-siblings.sh` is the only trigger those lanes have. It discovers
each repo's lane rather than hardcoding one, and **never exits 0 when a lane did not
actually run** — a repo not checked out on this machine, a missing `.venv` or
`node_modules`, or pytest exiting 2/3/4/5. A lane whose tests failed exits 1; a lane that
reported setup/collection errors but no failures exits 3. Only a repo that declares an
`offline` pytest marker is narrowed to it — every other repo runs its **default** lane,
network- and credential-dependent tests included, and that cost belongs to that repo.
Repos are located by
`scripts/lib/siblings.py`, which honours `SUITE_SIBLING_ROOT` and a per-repo
`SUITE_REPO_<NAME>` override and can find a repo checked out under a different root from
the others. `check-duplication.py` compares against the dated snapshot in
`docs/duplication-baseline.json`; `build-all.sh` runs it warn-only. What it ratchets is
**undeclared** duplication: a copy ignored by a tracked `.gitignore` of its own repo and
byte-identical to a file committed in another is generated and netted out mechanically (an
ignore from `.git/info/exclude` or a global excludes file does not count — neither travels
with the clone), and a group covered by an entry in `configs/twins.yaml` — the sites, the
property that must hold between them, a mandatory reason, and whether merging them is ruled
out — is declared and netted out too. A copy `configs/vendored.yaml` names and
`scripts/vendor.py` writes — the hook tooling and the shared contract tests — is netted
out while it is byte-identical to its source here; edit the source, run `scripts/vendor.py`,
and commit both repos. All three are reported on their own lines rather than
folded into a smaller number, and the declared count is ratcheted like the rest, so
declaring a twin takes a `--write-baseline --reason`; that the reason names the entry is
convention, non-empty is what the code enforces. See "Sibling repos" and "Duplication
baseline" in `docs/project-spec.md`.

## Services

| Service | Source Repo | Image | Port | Notes |
|---------|-----------|-------|------|-------|
| frontend | genetics-results-browser | genetics-results-browser | 3000 | React SPA via nginx |
| bff | genetics-results-browser (`bff/Dockerfile`) | genetics-results-browser-bff | 5000 | Backend-for-frontend: assembles the browser's `POST /v1/results` from the results-api fan-out, proxies the external LD API as `GET /api/v1/ld` (`LD_API_URL`) mygene.info as `GET /api/v1/gene_annotation` (`MYGENE_API_URL`) the gnomAD GraphQL API as `GET /api/v1/gene_constraint` (`GNOMAD_API_URL`) and the GTEx portal API as `GET /api/v1/gtex_expression` (`GTEX_API_URL`), summarizes results-api's GWAS credible sets around a gene as `GET /api/v1/gene_association/<gene>` for the gene page's variant association tab, passes other `/api/*` calls through |
| auth-gateway | — | nginx@sha256:65645c7b… (a 1.27-alpine build, pinned) | 8080 | Auth gateway (oauth2-proxy + routing) |
| oauth2-proxy | — | oauth2-proxy:v7.14.3 | 4180 | Browser login — OIDC against Keycloak, or Google directly where the broker is disabled |
| keycloak | keycloak/ (local build) | keycloak | 8080 | Identity broker (Google, Apple, Microsoft), served at `<domain>/auth`; on by default, skipped when `ENABLE_KEYCLOAK=false` |
| keycloak-postgres | — | postgres:16-alpine | 5432 | Keycloak database (PVC + daily `pg_dump` CronJob to GCS) |
| results-api | genetics-results-api | genetics-results-api | 4000 | FastAPI |
| chat-backend | genetics-mcp-server | genetics-mcp-server | 8000 | FastAPI, LLM chat with MCP tools |
| mcp-server | genetics-mcp-server | genetics-mcp-server | 8080 | Standalone MCP server (streamable HTTP) |
| db-api | genetics-results-db | genetics-results-db | 8080 | BigQuery query proxy (internal only) |
| sandbox | sandbox/ (local context; SDK from genetics-mcp-server) | sandbox | 8080 | Code-execution sandbox for model-authored Python: gVisor node pool, dedicated KSA with no GCP identity, one `emptyDir` and no other mount, reachable from chat-backend only. **Not applied unless `ENABLE_SANDBOX=true`**, which `deploy.sh` derives from `sandbox_pool_enabled` in `terraform.tfvars` (default false) |
| rag-service | genetics-rag-service | genetics-rag-service | 8000 | RAG document retrieval (internal only; skipped unless `ENABLE_RAG=true`) |
| url-fetcher | url-fetcher/ (local context; pure standard library) | url-fetcher | 8090 | Fetches a URL on chat-backend's behalf so the pod holding the secrets never dials an address a model chose: own KSA with no GCP identity, no mounted token, no secret, no volume, and the namespace's second egress policy (443 to public addresses only) |
| monitor | — (scripts/monitor/) | monitor | — | CronJob (daily, 08:00 UTC): health checks, BQ coverage, log alerts → Slack |
| analyze-conversations | genetics-mcp-server | genetics-mcp-server | — | CronJob (daily, 02:30 UTC): nightly conversation analysis written into `chat_history.db` on the chat-data PVC |

`build.sh url-fetcher` and `build-all.sh` both run `assert_fetcher_dockerfile_gated`
(`scripts/lib/env.sh`) before `docker build`. The image's own assertions
(`url-fetcher/build-checks.py`) run inside a builder stage, and BuildKit prunes a stage nothing
depends on — so a final stage that copies its modules straight from the context skips every
assertion and still exits 0. The gate refuses that Dockerfile from outside the build, which is
the only place it can be seen. It stays silent on a Dockerfile that is wired correctly, beyond
one `ok` line.

The chat-backend and mcp-server share the same Docker image but run different commands; the frontend
and bff share the same source repo but build different Dockerfiles.

One image runs outside the cluster: `cellxgene`, the single-cell expression pipeline, built from
genetics-results-munge (`MUNGE_BRANCH`; the branch must contain `docker/cellxgene/`, and the
build takes genetics-results-db as a second context for its BigQuery loader). It runs on Cloud
Batch on daly only, from the resources in `terraform/expression.tf`, and `build-all.sh` builds it
only when the deployment's tfvars set `expression_data_enabled = true` (`ENABLE_EXPRESSION=true`
forces it). How it runs and why it is wired that way: "Single-cell expression by cell type" in
`docs/project-spec.md`; who owns those resources in a shared project: `docs/environments.md`.

## Authentication

Authentication is handled by [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) behind an nginx auth-gateway. The auth-gateway uses nginx `auth_request` to validate each request against oauth2-proxy before proxying to backend services. Authenticated user email is passed via the `X-Goog-Authenticated-User-Email` header. That header is not itself a credential — results-api honours it only when the request also carries `Authorization: Bearer $INTERNAL_API_SECRET`, proving it came from an in-cluster proxy, and then still checks the address against the shared email allow-list; without the bearer the header is ignored and the request is unauthenticated. The BFF attaches that bearer on every upstream call, including the generic `/api` passthrough that forwards the identity header, so the two always arrive together on the browser path. **Shipping the two halves of that change in the wrong order locks all browser users out** — see [Deploying the trusted-proxy marker](#deploying-the-trusted-proxy-marker) under Updating Services.

Where the Keycloak identity broker is enabled, oauth2-proxy uses its `oidc` provider against Keycloak
(which in turn federates Google, Apple and Microsoft); otherwise it talks to Google directly. See
[docs/keycloak-apple-signin.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/keycloak-apple-signin.md).

- **Frontend, Chat backend**: Protected by oauth2-proxy. Unauthenticated users are redirected to the sign-in page (Google directly, or the Keycloak provider chooser). Only a page load is redirected; a background request from the page gets a 401 and the page reloads itself.
- **Results API**: Protected by oauth2-proxy for browser access, which routes through the BFF. Also supports `Authorization: Bearer` tokens for programmatic access — requests with a bearer token bypass both oauth2-proxy and the BFF and are validated directly by the backend (user-created tokens — the recommended path — Google Identity Tokens (deprecated) or internal shared secret). Both paths are throttled per caller at the gateway — per oauth2-proxy identity for a browser session, per token otherwise — with a concurrency cap and a per-minute rate set in `k8s/deployments/auth-gateway.yaml`; past either, nginx answers 429 before the request reaches the BFF or results-api. The ceilings sit well above what the browser UI issues and well below what a bulk script needs, so a region-by-region sweep has to serialise.
- **MCP server**: Not behind oauth2-proxy. Uses bearer token auth via `MCP_API_KEY`, user-created tokens (recommended), Google Identity Tokens (deprecated), or — where the broker is enabled — Keycloak OAuth 2.1 access tokens.
- **DB API**: Internal only (NetworkPolicy restricts access to chat-backend, mcp-server, the monitor CronJob (`monitor-policy.yaml`) and — where it is deployed — the sandbox), and additionally requires the `INTERNAL_API_SECRET` bearer token on every endpoint except `/health` — the NetworkPolicy alone is not a sufficient boundary, since mcp-server is allowed through it and is itself reachable from outside.
- **Internal service calls**: The chat-backend authenticates to results-api using a shared secret (`INTERNAL_API_SECRET`), auto-generated by `create-secrets.sh`.
- **Code execution requires a browser session, proven by a secret**: `run_analysis` dispatches only when the request carries `GATEWAY_IDENTITY_SECRET` (the `gateway-identity-secret` key of `genetics-secrets`, auto-generated by `create-secrets.sh`) in `X-Gateway-Auth`, which auth-gateway sets on its two chat locations after verifying an oauth2-proxy session. That key is mounted **only** into auth-gateway and chat-backend, so mcp-server and results-api — which hold `INTERNAL_API_SECRET` by design and can reach chat-backend on the pod network — cannot mint the provenance by choosing their own headers. Unset, it refuses every dispatch. Bounds in `docs/code-execution-security.md` §5, "Layer 2c".
- **Code-execution sandbox**: never holds `INTERNAL_API_SECRET`. chat-backend mints a short-lived (5 minute), audience-bound HS256 token per script execution, signed with a separate key (`SANDBOX_TOKEN_SIGNING_KEY`, also auto-generated by `create-secrets.sh`); db-api and results-api verify it, fail closed when the key is missing, and refuse to start at all when `SANDBOX_ENABLED=true` and either secret is unset. Both services then bound the execution in aggregate from in-process counters keyed on the token's `jti` — db-api 200 GB of BigQuery bytes, plus (since `genetics-results-suite-4h6.61`) the same request-count and concurrency rule results-api runs; results-api 1 GiB of response bytes — and both enforce 1000 requests and 4 concurrent requests (8 pod-wide) with a 4096-entry bound on the counter map. That is why the `replicas: 1` on both Deployments carries a comment saying it is load-bearing: scaling either up multiplies every one of those limits until the counters move to shared state. results-api's five and db-api's four are declared at their defaults in `k8s/deployments/results-api.yaml` and `k8s/deployments/db-api.yaml` so an operator can tune them without a rebuild, and either pod refuses to start on a value below 1 or on a pod-wide bound tighter than the per-execution one. **They bind only a request that presents a token** — a header-less request is never admitted — so results-api pairs them with an empty anonymous surface: with `ANONYMOUS_SURFACE_MINIMAL` on — its default, declared `"true"` in `k8s/deployments/results-api.yaml`, and forced by `SANDBOX_ENABLED=true` — `/healthz` is the only route it will answer without a resolved principal, and everything else 401s, so a script cannot shed its per-execution bounds by omitting the header (`genetics-results-suite-0lf`; the browser is unaffected because the BFF authenticates its upstream calls with the shared secret). That flag is deliberately **separate** from `SANDBOX_ENABLED`: while the surface keyed on the sandbox switch, disabling the sandbox during an incident silently re-opened six routes to anonymous callers. Its counterpart in genetics-mcp-server is `genetics-results-suite-618`: the tool executor used to send **no** `Authorization` header when `INTERNAL_API_SECRET` was unset, so the deployed entrypoints now refuse to start without it rather than making anonymous calls that no log can distinguish from authenticated ones. The remaining gap — the two pod-wide bounds are cross-tenant denial surfaces — is documented in `docs/code-execution-security.md` §4.

### Programmatic API access (per-user API key)

Create a key in the browser: the user menu → **MCP and API keys** → *Create key*. The value is shown
once; the same dialog lists and revokes your keys. A key expires after 90 days without use and every
use extends it by another 90. The same key works for both `/api` and `/mcp`.

```bash
curl -H "Authorization: Bearer <TOKEN>" https://your-domain.example.com/api/v1/...
```

This is the recommended path for scripts and pipelines: the key is issued by this deployment, is
revocable per user, and is attributable in the token store — none of which is true of a Google
Identity Token.

**A key can only be created in the browser.** `POST /chat/v1/tokens` requires an oauth2-proxy
browser session, so no bearer token — not an existing API key, not a Google Identity Token — can
mint one. A CI job or service account therefore cannot self-serve: a human signs in once and
creates the key for it. Once created the key works headlessly and does not expire while it is in
use (every use extends it by 90 days), so this is a one-time step, but plan for it before
migrating a fully headless caller off the deprecated Identity Token path.

#### Google Identity Token (deprecated)

```bash
TOKEN=$(gcloud auth print-identity-token)   # deprecated — prefer a per-user API key
curl -H "Authorization: Bearer $TOKEN" https://your-domain.example.com/api/v1/...
```

Still accepted, and it will not be switched off without notice, but do not build anything new on it
and migrate existing callers to a per-user API key. Reasons: the token expires after 1 hour; this
deployment does not issue it and therefore cannot revoke it for one person; and authorization on it
rests entirely on the email allow-list (`ALLOWED_EMAIL_DOMAINS` / `ALLOWED_EMAILS` from the
`bearer-auth-allowed` ConfigMap — see [Managing access](#managing-access) below). `GOOGLE_TOKEN_AUDIENCE`
does **not** narrow that: its default is the gcloud CLI's *public* OAuth client id, which anyone's
`gcloud auth print-identity-token` mints, so it buys cross-*OAuth-client* replay protection and
nothing more — it rejects a token minted for a different client id (ADC's `764086051850-…`, a
project-owned client), but not one the same user handed to another service that documents this same
`gcloud auth print-identity-token` flow, since that token carries the identical `aud`. See
"Programmatic credentials: why the per-user API key, not the Google id_token" in
[docs/project-spec.md](docs/project-spec.md).

### MCP server access (e.g. Claude Desktop or Claude Code)

```json
{
  "mcpServers": {
    "genetics": {
      "type": "streamable-http",
      "url": "https://your-domain.example.com/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_API_KEY>"
      }
    }
  }
}
```

`MCP_API_KEY` is the deployment-wide *shared* secret: one value for everyone, not attributable to a
person and not revocable for one. Prefer your own key from
[Programmatic API access](#programmatic-api-access-per-user-api-key) above — the same per-user key
works here, in exactly this header, and covers both `/api` and `/mcp`.

### Managing access

The allow-list has a single source of truth in terraform, so both the browser and bearer-token paths
stay in step — `deploy.sh` renders it into the oauth2-proxy `--authenticated-emails-file` ConfigMap
and into the `bearer-auth-allowed` ConfigMap that results-api, mcp-server and chat-backend consume
via `envFrom`:

- `oauth_email_domain` — comma-separated domains (e.g. `broadinstitute.org,finngen.fi`) whose Google
  accounts have access by default.
- `oauth_allowed_emails` — comma-separated individual addresses allowed in addition to those domains
  (e.g. Apple users on `me.com`/`icloud.com`/`privaterelay.appleid.com`).

Set them in the deployment's tfvars and re-run `./scripts/deploy.sh`. Where the Keycloak broker is
enabled the same two values are also enforced at first-broker-login, so a non-allowlisted federated
user never gets an account — re-run `scripts/keycloak-bind-allowlist.sh` after changing them (see
[docs/keycloak-apple-signin.md](https://github.com/fulltiltgenomics/genetics-results-suite-internal/blob/master/docs/keycloak-apple-signin.md)). The realm's SSO session lifespans
and the default-IdP redirect (`KEYCLOAK_DEFAULT_IDP`) are reconciled the same way, with
`DEPLOY_ENV=<env> scripts/keycloak-sync-login-policy.sh`.

**Temporary access without a deploy** (a conference, a visitor): set `ACCESS_GRANT_BUTTON_LABEL`
and `ACCESS_GRANT_EXPIRES_AT` (ISO 8601 with offset) plus the `SMTP_*`/`ACCESS_GRANT_EMAIL_*`
knobs in the deployment's `.env`, put the e-mail body in `k8s/configs/access-grant-email.yaml`, run
`scripts/keycloak-register-access-grants-client.sh` once where the broker is enabled, and deploy.
Admins then get an entry of that label in the "Help and data" menu: entering an address grants it until
the deadline, mails the person, and the grant propagates to oauth2-proxy and Keycloak on its own
(`docs/project-spec.md`, "Runtime access grants"). Per-user API keys of a granted address stop
working when the grant does. Unset the label to remove the button.

## Data Storage

- **Chat backend**: 10Gi PVC (`chat-data`) for SQLite databases and file attachments. Data persists across deployments, and is snapshotted daily (see `terraform/backups.tf`).
- **RAG service**: 50Gi PV/PVC (`rag-stores`) for document embedding stores. Uses a pre-provisioned GCE persistent disk.
- **Monitor**: 1Gi PVC (`monitor-data`) for the alert-deduplication SQLite database.
- **Keycloak**: 5Gi PVC (`keycloak-postgres-data`) for the Keycloak Postgres database, dumped daily to GCS.
- **All other services**: Stateless, no local storage.

## Logging

All services output structured JSON to stdout, automatically captured by GKE's fluentbit agent and sent to Cloud Logging. With `enable_log_sinks = true`, `terraform/logging.tf` also creates two Cloud Logging → BigQuery sinks: the `endpoint_access` usage logs of both results-api and db-api (stripped of variant, gene, phenotype etc. information), scoped to `k8s_container` resources in the `genetics` namespace, into `genetics_api_logs` — both services share the table `genetics_api_logs.stdout`, see `docs/project-spec.md` → Log sinks — and chat-backend container logs at severity ≥ INFO into `genetics_chat_logs`. `scripts/chat_usage_stats.sh` reports chat usage counts from the latter.

## Security

- Network policies source-scope **every** service, and `k8s/network-policies/` is the whole
  inventory — re-derive from it rather than from a list in prose. `auth-gateway` (8080) is the
  only service reached from outside, and the only one whose *ingress* uses an `ipBlock`
  (Google's LB and health-check ranges; no node CIDR, because a NEG fronts it so the load
  balancer talks to pod IPs directly — nginx therefore always sees the GFE's own address, never
  the client's, so client IPs cannot be filtered at this layer). Two pods have an **Egress**
  policy and no others do: the `sandbox`, which may reach two in-cluster services and nothing
  else, and `url-fetcher`, which may reach 443 on public addresses only — `0.0.0.0/0` with
  RFC1918, link-local and CGNAT excepted, which is the namespace's other `ipBlock`.
  `scripts/test-network-policies.py` asserts both halves of the inventory offline —
  including that no rule is `from`-less, that the fetcher's `except` blocks are all present,
  and that the sandbox is not among the pods admitted to the fetcher.
- Every workload under `k8s/` sets a `securityContext`; none runs with the container defaults.
  The per-workload uid and hardening flags are tabulated in `docs/project-spec.md` → Services,
  **generated from the manifests** by `scripts/gen-doc-blocks.py`, so re-read it rather than a
  list here. The shape of the decisions behind it: the baseline everywhere is
  `allowPrivilegeEscalation: false`, drop-`ALL` with nothing added back, and `RuntimeDefault`
  seccomp; `runAsNonRoot` and `readOnlyRootFilesystem` were added one image at a time, measured
  under the constraint rather than applied as a uniform block, because several images needed
  something specific (an `emptyDir` for a cache or a unix socket, an `fsGroup` matching an
  existing PVC's ownership, or — for the backup CronJob — capabilities its run-time
  `apt-get install` genuinely needs). No workload in the namespace mounts the `default`
  ServiceAccount token any more. The sandbox goes furthest, and its manifest and reasoning are
  `k8s/deployments/sandbox.yaml` and `docs/code-execution-security.md`.
- Workload Identity provides read-only GCP access (BigQuery + GCS) without key files
- HTTPS enforced via FrontendConfig redirect
- Google-managed SSL certificates
