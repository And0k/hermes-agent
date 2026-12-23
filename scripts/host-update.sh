#!/usr/bin/env bash
# The host's promotion pipeline for a source checkout that carries local
# commits on top of upstream. `hermes update` delegates here when
# ~/.hermes/config.yaml configures:
#
#   updates:
#     pipeline_command: scripts/host-update.sh
#
# (or when HERMES_UPDATE_PIPELINE names this script; a relative command
# resolves against the checkout's root, where the updater runs.)
#
# What it changes about a stock update: the merge and dependency sync run
# WITHOUT the fleet restart, the merged tree must pass a test slice before it
# is kept, and the restart is a separate, explicit step. A failed slice rolls
# the code back to the commit the update started from.
#
# Usage:
#   scripts/host-update.sh [--restart] [--tests "tests/a.py tests/b.py"] [hermes update args...]
#
#   --restart   restart the fleet after a green run (drains live work; a
#               gateway that cannot go idle keeps the restart pending)
#   --tests     the test files that prove the tree (default: the areas the
#               carried patches touch)
#
# Exit: 0 promoted (and restarted when asked), 1 updater or tests failed,
# 2 refused before changing anything.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
cd "$root"

restart=no
tests=()
update_args=()
while (($#)); do
  case $1 in
    --restart) restart=yes; shift ;;
    --tests) read -r -a tests <<<"${2:?--tests needs a quoted file list}"; shift 2 ;;
    --tests=*) read -r -a tests <<<"${1#--tests=}"; shift ;;
    --) shift; update_args+=("$@"); break ;;
    *) update_args+=("$1"); shift ;;
  esac
done

if [[ -n $(git status --porcelain) ]]; then
  echo "✗ host-update: the checkout is dirty; commit or stash first:" >&2
  git status --short >&2
  exit 2
fi

# The slice proves the areas this host's carried patches touch. Override with
# --tests when a merge moves into another area.
if ((${#tests[@]} == 0)); then
  tests=(
    tests/acp_adapter/test_session_mcp_ownership.py
    tests/gateway/test_local_automation.py
    tests/gateway/test_restart_resume_pending.py
    tests/gateway/test_session_queue_batch.py
    tests/gateway/test_unviewed_completion_notes.py
    tests/gateway/test_warning_notifications.py
  )
fi

head=$(git rev-parse HEAD)
echo "▶ host-update: hermes update (no fleet restart) from $head"
if ! hermes update --no-pipeline --no-gateway-restart "${update_args[@]}"; then
  echo "✗ host-update: the updater failed; the checkout is left where it stopped" >&2
  if [[ -n $(git ls-files --unmerged) ]]; then
    echo "  unresolved merge paths (recorded, not guessed):" >&2
    git diff --name-only --diff-filter=U >&2
    echo "  resolve them, or 'git merge --abort' to return to $head" >&2
  fi
  exit 1
fi

echo "▶ host-update: proving the updated tree with ${#tests[@]} test file(s)"
if ! scripts/run_tests.sh --file-retries 2 "${tests[@]}"; then
  echo "✗ host-update: the updated tree is red; rolling the code back to $head" >&2
  git reset --hard "$head" >&2
  echo "  dependencies stay on the generation the updater staged; if imports" >&2
  echo "  complain, 'hermes pm repair' re-syncs the recorded environment." >&2
  exit 1
fi

if [[ $restart == yes ]]; then
  echo "▶ host-update: restarting the fleet"
  hermes gateway restart
else
  echo "✓ host-update: code and dependencies are updated and tested; the fleet restart is a separate step:"
  echo "    hermes gateway restart     # drains live work, restarts on idle"
fi
