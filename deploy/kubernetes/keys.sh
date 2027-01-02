# Give the gateway the keys of .env, or change them, and give the database its
# passwords. Run it from the folder of the repository:
#
#   sh deploy/kubernetes/keys.sh
#
# kubectl could read .env itself, but it takes quotes as part of a key, and an
# empty key as a good one. The gateway would then not start, or not refund.
#
# uv reads it well, but it prefers a key that this terminal already has, which
# may be an old one. So the terminal's are taken away first.
#
# The keys go to kubectl through a pipe, so they are not in the list of
# programs, where anybody on this computer could read them.
set -eu
env -u ANTHROPIC_API_KEY -u STRIPE_API_KEY uv run --no-project --env-file .env sh -euc '
  : "${ANTHROPIC_API_KEY:?paste it in .env}" "${STRIPE_API_KEY:?paste it in .env}"
  printf "ANTHROPIC_API_KEY=%s\nSTRIPE_API_KEY=%s\n" "$ANTHROPIC_API_KEY" "$STRIPE_API_KEY" |
    kubectl --namespace helpdeskly create secret generic keys \
      --from-env-file=/dev/stdin --dry-run=client --output=yaml |
    kubectl apply --server-side --filename=-
'

# PostgreSQL takes its passwords only once, when its disk is empty. So they are
# made up the first time and never change here. Nobody needs to know them.
if ! kubectl --namespace helpdeskly get secret database --output=name 2>/dev/null; then
  for name in POSTGRES HELPDESKLY HELPDESKLY_READER; do
    echo "${name}_PASSWORD=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
  done |
    kubectl --namespace helpdeskly create secret generic database \
      --from-env-file=/dev/stdin
fi