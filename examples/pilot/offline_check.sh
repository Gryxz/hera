#!/usr/bin/env bash
# Offline rehearsal of the pilot steps on the toy task: no model, no network, no key.
# Run from the root of the hera checkout, with the venv's hera first on PATH:
#     . .venv/bin/activate && bash examples/pilot/offline_check.sh
# Add UNSANDBOXED=1 on a machine with no sandbox (a root container, for example); never for the real pilot.
# It uses a scratch HERA_HOME under /tmp and touches nothing in ~/.hera.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d /tmp/hera-pilot-offline.XXXXXX)"
export HERA_HOME="$WORK/home"
FLAG=""; [ "${UNSANDBOXED:-0}" = "1" ] && FLAG="--allow-unsandboxed"

python3 "$HERE/make_toy_repo.py" "$WORK/toy-repo"
hera init
printf '[[repo]]\nid = "toy-textkit"\npath = "%s"\nclass = "public"\n' "$WORK/toy-repo" > "$HERA_HOME/policy/policy.toml"

SUMMARY=$(hera summary import "$HERE/SUMMARY.toml" | sed -n 's/^summary hash: //p')
hera summary approve "$SUMMARY" --by human:rehearsal --may-leave-machine no
CS=$(hera checks freeze --task toy-slugify --repo "$WORK/toy-repo" --spec "$HERE/SPEC.toml" \
       --summary "$SUMMARY" $FLAG | tee /dev/stderr | sed -n 's/^check-set hash: //p')

BARE="$HERA_HOME/work/toy-slugify/repo.git"
for name in correct overfit; do                 # make each candidate a commit inside the task's repository
    git clone -q "$WORK/toy-repo" "$WORK/cand-$name"
    cp "$HERE/candidates/$name/textkit.py" "$WORK/cand-$name/"
    git -C "$WORK/cand-$name" -c user.name=E -c user.email=e@example.invalid commit -qam "candidate $name"
    git --git-dir="$BARE" fetch -q "$WORK/cand-$name" "main:refs/heads/cand-$name"
    echo "== hera verify: candidate $name (expect: $([ $name = correct ] && echo PASS || echo OVERFIT))"
    hera verify --task toy-slugify --checkset "$CS" --commit "$(git --git-dir="$BARE" rev-parse "cand-$name")" $FLAG || true
done
echo "scratch folder (safe to delete): $WORK"
