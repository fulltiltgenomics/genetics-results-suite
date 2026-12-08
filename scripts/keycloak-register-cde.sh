#!/bin/bash
set -euo pipefail

# Register (or reconcile) one CDE Portal environment on the RUNNING Keycloak "genetics" realm:
# its confidential client, its STS as an identity provider for the RFC 7523 jwt-bearer grant, and
# the client policy that gates its assertions. The same shape keycloak-register-brainzzz.sh gives
# brainzzz, minus the browser login: the client has no standard flow and no redirect URIs.
#
#   keycloak-register-cde.sh dev|prod
#
# CDE Portal's dev and prod are separate partners here (scripts/lib/keycloak-cde.sh), each named
# cde-portal-<env>, and both may be registered on one realm.
#
# The realm import only runs on a fresh DB, so the templates under keycloak/ do NOT affect an
# already-imported realm — this reconciles the live one via the admin API from the same templates
# deploy.sh renders, so the two cannot drift. Idempotent; re-run to rotate the secret or move the
# STS issuer or its keys.
#
# The grant never creates users: Keycloak resolves the assertion's `sub` through an existing
# federated-identity link to the provider and answers `invalid_grant` "User not found" otherwise.
# Linking is scripts/keycloak-link-cde-users.sh or the partner's own POST /provision/<alias>, and
# it is the access control on this path.
#
# Inputs (from .env.<DEPLOY_ENV>, kept out of version control; <ENV> is DEV or PROD):
#   CDE_<ENV>_CLIENT_SECRET   confidential client secret; share this with the CDE Portal developer
#   CDE_<ENV>_STS_ISSUER      the `iss` of the assertions
#   CDE_<ENV>_STS_JWKS_URL    signing keys (default <issuer>/jwks.json); must be reachable unauthenticated
#   CDE_<ENV>_STS_PUBLIC_KEY  static verifying key instead of the URL
#   OAUTH_RESOURCE_URL        the /mcp audience (default: derived from the deployment's KC_HOSTNAME)
#   DEPLOY_ENV                selects the deployment (scripts/lib/env.sh); the kubectl context must
#                             be the one its tfvars names, as for rollout.sh and create-secrets.sh

CDE_ENV="${1:-}"
case "${CDE_ENV}" in
  dev|prod) ;;
  *) echo "usage: $0 dev|prod" >&2; exit 1 ;;
esac

NAMESPACE="${NAMESPACE:-genetics}"
REALM="${KC_REALM:-genetics}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

. "${SCRIPT_DIR}/lib/env.sh"
. "${SCRIPT_DIR}/lib/keycloak-cde.sh"
CLIENT_ID="$(cde_alias "${CDE_ENV}")"
IDP_ALIAS="${CLIENT_ID}"
ENV_UPPER="$(printf '%s' "${CDE_ENV}" | tr '[:lower:]' '[:upper:]')"
resolve_deploy_env
load_deploy_env
require_kube_context \
  "keycloak-register-cde.sh" \
  "client registration" \
  "Registering CDE Portal here" \
  "Keycloak" \
  "    That is one deployment's CDE Portal credential and trust root being wired into another cluster's realm."

[ -n "$(cde_knob "${CDE_ENV}" CLIENT_SECRET)" ] \
  || { echo "Set CDE_${ENV_UPPER}_CLIENT_SECRET (confidential client secret) in ${ENV_FILE}" >&2; exit 1; }
STS_ISSUER="$(cde_knob "${CDE_ENV}" STS_ISSUER)"
[ -n "${STS_ISSUER}" ] \
  || { echo "Set CDE_${ENV_UPPER}_STS_ISSUER (the iss of the assertions) in ${ENV_FILE}" >&2; exit 1; }
OAUTH_EMAIL_DOMAIN="${OAUTH_EMAIL_DOMAIN:-$(tfvar oauth_email_domain)}"
: "${OAUTH_EMAIL_DOMAIN:?oauth_email_domain missing from ${TFVARS}}"

kube() { kubectl --context "${ACTING_CONTEXT}" -n "${NAMESPACE}" "$@"; }
POD="$(kube get pods -l app=keycloak -o jsonpath='{.items[0].metadata.name}')"
AU="$(kube get secret keycloak-secrets -o jsonpath='{.data.admin-user}' | base64 -d)"
AP="$(kube get secret keycloak-secrets -o jsonpath='{.data.admin-password}' | base64 -d)"
KC_HOSTNAME="$(kube get deploy keycloak -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="KC_HOSTNAME")].value}')"
REALM_ISSUER="${KC_HOSTNAME%/}/realms/${REALM}"
OAUTH_RESOURCE_URL="${OAUTH_RESOURCE_URL:-${KC_HOSTNAME%/auth}/mcp}"
export OAUTH_RESOURCE_URL OAUTH_EMAIL_DOMAIN

# the pod's root filesystem is read-only, so kcadm's config file has to go under /tmp
KC_CONFIG="--config /tmp/kcadm-cde.config"
kc() { kube exec "${POD}" -- /opt/keycloak/bin/kcadm.sh "$@" ${KC_CONFIG}; }
# bodies carry the client secret, so they travel over stdin, never on a command line
kc_body() { kube exec -i "${POD}" -- /opt/keycloak/bin/kcadm.sh "$@" -r "${REALM}" -f - ${KC_CONFIG}; }
jget() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

echo "Authenticating kcadm against ${POD} (${ACTING_CONTEXT})..."
kc config credentials --server http://localhost:8080 --realm master --user "${AU}" --password "${AP}" >/dev/null

# --- client -------------------------------------------------------------------------------------
CLIENT_JSON="$(render_cde_client "${CDE_ENV}" "${ROOT_DIR}/keycloak/cde-client.json.template")"
CID="$(kc get clients -r "${REALM}" -q clientId="${CLIENT_ID}" | jget 'd[0]["id"] if d else ""')"
if [ -z "${CID}" ]; then
  echo "Creating client '${CLIENT_ID}'..."
  printf '%s' "${CLIENT_JSON}" | kc_body create clients
  CID="$(kc get clients -r "${REALM}" -q clientId="${CLIENT_ID}" | jget 'd[0]["id"]')"
else
  echo "Client '${CLIENT_ID}' exists (${CID}); updating..."
  # a client update manages neither mappers nor scopes, so those keys are dropped from the body
  # and the mapper reconciled below; attributes present in the body are set, absent ones left alone
  printf '%s' "${CLIENT_JSON}" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); [d.pop(k,None) for k in ("protocolMappers","defaultClientScopes")]; print(json.dumps(d))' \
    | kc_body update "clients/${CID}"
fi

# the mcp-audience mapper: access tokens must carry aud=${OAUTH_RESOURCE_URL} or mcp-server rejects
# them. Delete-then-create, because an in-place mapper update needs the id inside the body
MAPPER_JSON="$(printf '%s' "${CLIENT_JSON}" | jget 'json.dumps(next(m for m in d["protocolMappers"] if m["name"]=="mcp-audience"))')"
MID="$(kc get "clients/${CID}/protocol-mappers/models" -r "${REALM}" | jget 'next((m["id"] for m in d if m.get("name")=="mcp-audience"), "")')"
[ -n "${MID}" ] && kc delete "clients/${CID}/protocol-mappers/models/${MID}" -r "${REALM}"
echo "Setting mcp-audience mapper (aud=${OAUTH_RESOURCE_URL})..."
printf '%s' "${MAPPER_JSON}" | kc_body create "clients/${CID}/protocol-mappers/models"

# --- STS identity provider + client policy -------------------------------------------------------
# the jwt-authorization-grant provider type exists from Keycloak 26.6; on an older server the
# create below fails with an opaque 400, so say what is actually missing
KC_VERSION="$(kc get serverinfo | jget 'd["systemInfo"]["version"]')"
case "${KC_VERSION}" in
  26.[0-5].*|2[0-5].*) echo "ERROR: Keycloak ${KC_VERSION} predates the JWT Authorization Grant (26.6). Roll the keycloak image first." >&2; exit 1 ;;
esac

STS_JSON="$(render_cde_sts "${CDE_ENV}" "${ROOT_DIR}/keycloak/cde-sts.json.template")"
IDP_JSON="$(printf '%s' "${STS_JSON}" | jget 'json.dumps(d["identityProvider"])')"
JWKS_URL="$(printf '%s' "${IDP_JSON}" | jget 'd["config"]["jwksUrl"]')"
if [ -n "${JWKS_URL}" ]; then
  # Keycloak fetches the keys lazily, on the first assertion, so a URL it cannot read fails as
  # "Invalid signature" much later and far from here. Check from this machine now.
  # a warning, not a refusal: the provider has to exist for users to be linked and provisioned
  # against it before the partner has published its keys, and the grant is unusable either way
  # until the keys can be read
  JWKS_WARNING=""
  if ! curl -sSf -m 15 -o /dev/null -H 'Accept: application/json' "${JWKS_URL}" \
     || ! curl -sS -m 15 -H 'Accept: application/json' "${JWKS_URL}" | python3 -c 'import json,sys; assert json.load(sys.stdin)["keys"]' 2>/dev/null; then
    JWKS_WARNING="WARNING: ${JWKS_URL} is not an unauthenticated JWKS document (unresolvable, redirect, non-200, or no 'keys').
         Every assertion will fail with \"Invalid signature\" until CDE Portal publishes it,
         or CDE_${ENV_UPPER}_STS_PUBLIC_KEY is set to the key and this script re-run."
    echo "${JWKS_WARNING}" >&2
  fi
fi

if kc get "identity-provider/instances/${IDP_ALIAS}" -r "${REALM}" >/dev/null 2>&1; then
  echo "IdP '${IDP_ALIAS}' exists; replacing its config from the template..."
  # a full PUT rather than a merge, so a key source that was switched (URL -> static key) does not
  # leave the old one behind; the internalId has to ride along for Keycloak to accept the body
  INTERNAL_ID="$(kc get "identity-provider/instances/${IDP_ALIAS}" -r "${REALM}" | jget 'd["internalId"]')"
  printf '%s' "${IDP_JSON}" \
    | python3 -c "import json,sys; d=json.load(sys.stdin); d['internalId']='${INTERNAL_ID}'; print(json.dumps(d))" \
    | kc_body update "identity-provider/instances/${IDP_ALIAS}"
else
  echo "Creating IdP '${IDP_ALIAS}' (issuer ${STS_ISSUER})..."
  printf '%s' "${IDP_JSON}" | kc_body create identity-provider/instances
fi

# client policies are one realm-wide document each: merge ours in by name, keep the rest
echo "Setting client profile and policy '${IDP_ALIAS}-assertion' (sub pinned to @${OAUTH_EMAIL_DOMAIN})..."
for kind in profiles policies; do
  key="clientProfile"; [ "${kind}" = policies ] && key="clientPolicy"
  kc get "client-policies/${kind}" -r "${REALM}" \
    | python3 -c "
import json,sys
doc=json.load(sys.stdin); ours=json.loads(sys.argv[1])['${key}']
items=[x for x in doc.get('${kind}',[]) if x['name']!=ours['name']]+[ours]
print(json.dumps({'${kind}': items}))" "${STS_JSON}" \
    | kc_body update "client-policies/${kind}"
done

LINKED="$(kc get users -r "${REALM}" -q idpAlias="${IDP_ALIAS}" -q max=1000 | jget 'len(d)')"
cat <<EOF

Done. Keycloak ${KC_VERSION}, realm '${REALM}' on ${ACTING_CONTEXT}:
  client            ${CLIENT_ID}  (aud ${OAUTH_RESOURCE_URL}; jwt-bearer grant enabled for IdP '${IDP_ALIAS}')
  identity provider ${IDP_ALIAS}  issuer=${STS_ISSUER}  keys=${JWKS_URL:-<static CDE_${ENV_UPPER}_STS_PUBLIC_KEY>}
  client policy     ${IDP_ALIAS}-assertion: sub matches [^@]+@${OAUTH_EMAIL_DOMAIN}, act present
  linked users      ${LINKED}  (scripts/keycloak-link-cde-users.sh ${CDE_ENV}; an unlinked sub gets invalid_grant "User not found")

Give the CDE Portal developer:
  token endpoint  ${REALM_ISSUER}/protocol/openid-connect/token
  grant_type      urn:ietf:params:oauth:grant-type:jwt-bearer   with client_id=${CLIENT_ID}, client_secret, assertion=<JWT>
  assertion       RS256 by a key at ${JWKS_URL:-<the registered key>}; iss=${STS_ISSUER}; aud=${REALM_ISSUER} (exactly one value);
                  sub=<user email> (the link key: keep it the email); exp within 300 s; unique jti (no reuse); act present
  response        access_token for aud ${OAUTH_RESOURCE_URL}, no refresh token; send it as Bearer to ${OAUTH_RESOURCE_URL}
  provisioning    on invalid_grant "User not found": POST ${KC_HOSTNAME%/auth}/provision/${CLIENT_ID} {"email"} with a
                  client_credentials token of this client (chat-backend; BROKER_PROVISIONING_CLIENTS), then retry
${JWKS_WARNING:+
${JWKS_WARNING}}
EOF
