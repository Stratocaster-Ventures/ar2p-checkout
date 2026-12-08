#!/usr/bin/env bash
# Deploy AR2PCheckoutApp-<stage> from fresh, detached worktrees of origin/main of BOTH repos (this one and ar2p,
# which the Lambda bundle installs from vendor/ar2p), never from working trees (readiness S8).
#
# Usage: AR2P=/path/to/ar2p scripts/deploy_clean.sh <stage> [-c key=value ...]
#   AR2P defaults to the sibling ../ar2p. AWS credentials in the environment (AWS_PROFILE=ar2p AWS_REGION=us-east-2).
#   Prod needs Jose's go and the PROD_CONTEXT values (app_stack.py). The stack is tagged commit=<sha> and
#   ar2pCommit=<sha>; the script prints both for the deploy note.
# Security-sensitive changes (IAM/KMS broadening) need a TTY to approve. Unattended, set CDK_REQUIRE_APPROVAL=never
# only after reading that security diff (run once without it: it prints the diff and stops).
set -euo pipefail
stage=${1:?usage: scripts/deploy_clean.sh <stage> [-c key=value ...]}
shift
for arg in "$@"; do  # the script owns these: the stage picks the stack, the SHAs must be what ships
  case "$arg" in stage=* | gitSha=* | ar2pSha=*) echo "don't pass $arg; the script sets it" >&2; exit 2 ;; esac
done
root=$(git rev-parse --show-toplevel)
ar2p=$(cd "${AR2P:-$root/../ar2p}" && git rev-parse --show-toplevel)
for repo in "$root" "$ar2p"; do git -C "$repo" fetch --quiet origin main; done
sha=$(git -C "$root" rev-parse origin/main)
ar2p_sha=$(git -C "$ar2p" rev-parse origin/main)
tmp=$(mktemp -d)
cleanup() {  # only what this script made; set before the adds so a failed second add still cleans the first
  git -C "$root" worktree remove --force "$tmp/checkout" 2>/dev/null || true
  git -C "$ar2p" worktree remove --force "$tmp/ar2p" 2>/dev/null || true
  rm -rf "$tmp"
  git -C "$root" worktree prune
  git -C "$ar2p" worktree prune
}
trap cleanup EXIT
git -C "$root" worktree add --quiet --detach "$tmp/checkout" "$sha"
git -C "$ar2p" worktree add --quiet --detach "$tmp/ar2p" "$ar2p_sha"

cd "$tmp/checkout"
make ar2p-link AR2P="$tmp/ar2p"
make check  # the CI gate (here with the ar2p tests too), on exactly the code that ships
cd infra
stack="AR2PCheckoutApp-$stage"
out="$tmp/cdk.out"
npx --yes aws-cdk@2 synth "$stack" -c stage="$stage" -c gitSha="$sha" -c ar2pSha="$ar2p_sha" "$@" -o "$out" --quiet
# cdk's own S3 asset upload has stalled for over an hour here (Dec 8). Upload missing zip assets with the AWS CLI
# first; cdk then finds them by key and skips publishing. The key is the source hash, so any zip of the dir is fine.
account=$(aws sts get-caller-identity --query Account --output text)
region=${AWS_REGION:-${AWS_DEFAULT_REGION:?set AWS_REGION}}
python3 -I -c '
import json, sys
for a in json.load(open(sys.argv[1]))["files"].values():
    if a["source"].get("packaging") == "zip":
        for d in a["destinations"].values():
            b = d["bucketName"].replace("${AWS::AccountId}", sys.argv[2]).replace("${AWS::Region}", sys.argv[3])
            print(a["source"]["path"], b, d["objectKey"])
' "$out/$stack.assets.json" "$account" "$region" | while read -r path bucket key; do
  if aws s3api head-object --bucket "$bucket" --key "$key" >/dev/null 2>&1; then continue; fi
  (cd "$out/$path" && zip -qr -X "$tmp/$key" .)
  aws s3 cp "$tmp/$key" "s3://$bucket/$key" --only-show-errors --cli-read-timeout 120
  echo "uploaded $key"
done
npx --yes aws-cdk@2 deploy "$stack" --app "$out" --require-approval "${CDK_REQUIRE_APPROVAL:-broadening}"
echo "deployed AR2PCheckoutApp-$stage from ar2p-checkout@$sha with ar2p@$ar2p_sha"
