# Give the gateway its keys, or change them. Run it from the folder of the
# repository, and uv reads .env:
#
#   uv run --env-file .env sh k8s/keys.sh
#
# kubectl could read .env itself, but it takes quotes as part of a key, and an
# empty key as a good one. The gateway would then not start, or not refund.
set -eu
: "${ANTHROPIC_API_KEY:?paste it in .env}" "${STRIPE_API_KEY:?paste it in .env}"

# The keys go through a pipe, so they are not in the list of programs, where
# anybody on this computer could read them.
printf 'ANTHROPIC_API_KEY=%s\nSTRIPE_API_KEY=%s\n' "$ANTHROPIC_API_KEY" "$STRIPE_API_KEY" |
  kubectl --namespace helpdeskly create secret generic keys \
    --from-env-file=/dev/stdin --dry-run=client --output=yaml |
  kubectl apply --server-side --filename=-