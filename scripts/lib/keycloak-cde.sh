# Rendering of keycloak/cde-client.json.template and keycloak/cde-sts.json.template, shared by
# deploy.sh (realm import) and keycloak-register-cde.sh (live realm) so the two cannot drift.
#
# CDE Portal is two partners to Keycloak, because a client names exactly one identity provider
# for the grant: each of its environments in CDE_ENVS gets its own client, provider and policy,
# all named cde-portal-<env>.
#
# Knobs, from .env.<DEPLOY_ENV>, per environment (<ENV> is DEV or PROD):
#   CDE_<ENV>_CLIENT_SECRET   confidential client secret
#   CDE_<ENV>_STS_ISSUER      the `iss` of that environment's assertions; unset means it is off
#   CDE_<ENV>_STS_JWKS_URL    where Keycloak fetches the signing keys (default: <issuer>/jwks.json)
#   CDE_<ENV>_STS_PUBLIC_KEY  a static verifying key (PEM body or JWKS) used INSTEAD of the JWKS
#                             URL, for when the URL is not reachable from the cluster
# OAUTH_EMAIL_DOMAIN and OAUTH_RESOURCE_URL must be set by the caller: the `sub` claim is pinned
# to that domain by client policy, and the resource URL is the audience of the tokens issued.

CDE_ENVS="dev prod"

cde_alias() { printf 'cde-portal-%s' "$1"; }

# $1 environment, $2 knob suffix
cde_knob() {
  local var
  var="CDE_$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')_$2"
  printf '%s' "${!var:-}"
}

cde_sts_enabled() { [ -n "$(cde_knob "$1" STS_ISSUER)" ]; }

# comma-separated aliases of the environments whose STS is configured
cde_enabled_aliases() {
  local env out=""
  for env in ${CDE_ENVS}; do
    cde_sts_enabled "${env}" && out="${out:+${out},}$(cde_alias "${env}")"
  done
  printf '%s' "${out}"
}

render_cde_client() {
  local env="$1" template="$2"
  : "${OAUTH_RESOURCE_URL:?}"
  CDE_ALIAS="$(cde_alias "${env}")" CDE_CLIENT_SECRET="$(cde_knob "${env}" CLIENT_SECRET)" \
    envsubst '${CDE_ALIAS} ${CDE_CLIENT_SECRET} ${OAUTH_RESOURCE_URL}' < "${template}"
}

# echo the rendered template; the caller picks the pieces out
render_cde_sts() {
  local env="$1" template="$2"
  : "${OAUTH_EMAIL_DOMAIN:?}"
  local issuer public_key use_jwks="true" jwks_url
  issuer="$(cde_knob "${env}" STS_ISSUER)"
  : "${issuer:?}"
  public_key="$(cde_knob "${env}" STS_PUBLIC_KEY)"
  jwks_url="$(cde_knob "${env}" STS_JWKS_URL)"
  jwks_url="${jwks_url:-${issuer%/}/jwks.json}"
  if [ -n "${public_key}" ]; then
    use_jwks="false"
    jwks_url=""
  fi
  # a Java regex inside a JSON string: the dot is escaped once for the regex and once for JSON
  local domain_regex="${OAUTH_EMAIL_DOMAIN//./\\\\.}"
  CDE_ALIAS="$(cde_alias "${env}")" CDE_STS_ISSUER="${issuer}" CDE_STS_USE_JWKS="${use_jwks}" \
  CDE_STS_JWKS_URL="${jwks_url}" CDE_STS_PUBLIC_KEY="${public_key}" \
  CDE_SUB_REGEX="[^@]+@${domain_regex}" \
    envsubst '${CDE_ALIAS} ${CDE_STS_ISSUER} ${CDE_STS_USE_JWKS} ${CDE_STS_JWKS_URL} ${CDE_STS_PUBLIC_KEY} ${CDE_SUB_REGEX}' \
    < "${template}"
}
