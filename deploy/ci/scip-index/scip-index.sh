#!/usr/bin/env bash
# Build SCIP indexes for new commits and publish them as GitHub release assets.
#
# This runs in the sqlparse fork's GitHub Actions, so the host that runs Agent Team
# never has to start Node. The memory service reads these files through
# `python -m services.memory.app.prewarm --from <release URL> --download-only`.
# Source of truth: agent-team/deploy/ci/scip-index/. The fork holds copies under
# .github/ (workflows/scip-index.yml and scripts/scip-index.sh).
#
#   scip-index.sh install-tools   install scip-python and scip at the pinned versions
#   scip-index.sh run             build and publish (the default)
#
# Settings, all environment variables:
#   REPO         owner/name of the repository holding the release (default $GITHUB_REPOSITORY)
#   TAG          release tag that holds the assets            (default scip-indexes)
#   PROJECT      scip-python project name                      (default sqlparse)
#                must equal SCIP_PROJECT_NAME of the memory service
#   AFTER        commit to index up to                         (default HEAD)
#   BEFORE       commit the previous push ended at; empty or all zeros means none
#   RECENT       with no usable BEFORE, index this many commits ending at AFTER (default 1)
#   MAX_COMMITS  most commits built in one run, newest first   (default 25, at most 200)
#   MAX_ASSETS   most assets kept in the release               (default 900; GitHub allows 1000)
#   DRY_RUN      1 builds and checks but publishes nothing and never calls gh
#   OUT_DIR      where <sha>.json.gz files are written         (default ./scip-out)
#   GH_TOKEN     used by gh only, never printed
#
# For every commit it needs, the memory service also loads the parents the commit is
# diffed against, so those are built too. Each published asset is <sha>.json.gz, the
# JSON that `scip print --json` writes, compressed.
#
# Exit codes: 0 done (or nothing to do), 1 a build or upload failed, 2 bad input.

set -euo pipefail

# Same versions as the service image (services/memory/Dockerfile, deploy/runner/Dockerfile).
# deploy/tests/test_ci_scip_index.py fails if these drift from the Dockerfiles.
SCIP_PYTHON_VERSION="0.6.6"
SCIP_VERSION="0.10.0"
SCIP_SHA256_LINUX_AMD64="eeb28ebbff443c01609fb1691809958f3f0c7a8651af689a5bc8560061cd8ab0"

usage() {
  echo "usage: scip-index.sh [run|install-tools]" >&2
}

die_input() {
  echo "scip-index: bad input: $*" >&2
  exit 2
}

install_tools() {
  [[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]] \
    || die_input "install-tools supports Linux x86_64 only (the checksum is for that build)"
  local tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  npm install --global "@sourcegraph/scip-python@${SCIP_PYTHON_VERSION}"
  curl -fsSL --retry 3 -o "$tmp/scip.tar.gz" \
    "https://github.com/scip-code/scip/releases/download/v${SCIP_VERSION}/scip-linux-amd64.tar.gz"
  echo "${SCIP_SHA256_LINUX_AMD64}  $tmp/scip.tar.gz" | sha256sum --check --strict -
  tar -xzf "$tmp/scip.tar.gz" -C "$tmp" scip
  sudo install -m 0755 "$tmp/scip" /usr/local/bin/scip
  echo "scip-python: $(scip-python --version 2>&1 | head -1)"
  echo "scip:        $(scip --version 2>&1 | head -1)"
}

# ---------------------------------------------------------------- settings and checks

REPO="${REPO-${GITHUB_REPOSITORY-}}"
TAG="${TAG-scip-indexes}"
PROJECT="${PROJECT-sqlparse}"
AFTER="${AFTER-HEAD}"
BEFORE="${BEFORE-}"
RECENT="${RECENT-1}"
MAX_COMMITS="${MAX_COMMITS-25}"
MAX_ASSETS="${MAX_ASSETS-900}"
DRY_RUN="${DRY_RUN-0}"
OUT_DIR="${OUT_DIR-./scip-out}"

in_range() { # value min max
  [[ "$1" =~ ^[0-9]{1,6}$ ]] && ((10#$1 >= $2 && 10#$1 <= $3))
}

validate() {
  [[ "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die_input "REPO must look like owner/name"
  [[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die_input "TAG may hold letters, digits, . _ - only"
  [[ "$PROJECT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die_input "PROJECT must be a plain name"
  in_range "$RECENT" 1 200 || die_input "RECENT must be a number from 1 to 200"
  in_range "$MAX_COMMITS" 1 200 || die_input "MAX_COMMITS must be a number from 1 to 200"
  in_range "$MAX_ASSETS" 1 999 || die_input "MAX_ASSETS must be a number from 1 to 999"
  [[ "$DRY_RUN" == "0" || "$DRY_RUN" == "1" || -z "$DRY_RUN" ]] || die_input "DRY_RUN must be 0 or 1"
  [[ -z "$BEFORE" || "$BEFORE" =~ ^[0-9a-f]{40}$ ]] || die_input "BEFORE must be empty or a 40-character SHA"
  AFTER_SHA="$(git rev-parse --verify --quiet --end-of-options "${AFTER}^{commit}" 2>/dev/null)" \
    || die_input "AFTER does not name a commit in this clone"
  [[ "$AFTER_SHA" =~ ^[0-9a-f]{40}$ ]] || die_input "AFTER did not resolve to a full SHA"
}

# ---------------------------------------------------------------- what to build

declare -a CANDIDATES=()

plan() {
  local -a all=() new=() outside=()
  local -A pick=() seen=()
  local sha parent

  mapfile -t all < <(git rev-list --topo-order --reverse "$AFTER_SHA")

  # The push's own commits, when its "before" commit is known in this clone.
  if [[ -n "$BEFORE" && ! "$BEFORE" =~ ^0+$ ]] && git cat-file -e "${BEFORE}^{commit}" 2>/dev/null; then
    while IFS= read -r sha; do [[ -z "$sha" ]] || pick[$sha]=1; done \
      < <(git rev-list "${BEFORE}..${AFTER_SHA}")
  fi
  # Plus the last RECENT commits. GitHub keeps one waiting run per concurrency group, so
  # a run can be replaced while it waits; the next run fills that gap from here.
  while IFS= read -r sha; do [[ -z "$sha" ]] || pick[$sha]=1; done \
    < <(git rev-list -n "$RECENT" "$AFTER_SHA")

  # Oldest first, parents before children, so "the last N of these" means the newest.
  for sha in "${all[@]}"; do
    if [[ -n "${pick[$sha]-}" ]]; then
      new+=("$sha")
      seen[$sha]=1
    fi
  done
  # The memory service also loads the parents a commit is diffed against.
  for sha in ${new[@]+"${new[@]}"}; do
    for parent in $(git rev-list --parents -n 1 "$sha" | cut -s -d' ' -f2-); do
      if [[ -z "${seen[$parent]-}" ]]; then
        seen[$parent]=1
        outside+=("$parent")
      fi
    done
  done
  CANDIDATES=(${outside[@]+"${outside[@]}"} ${new[@]+"${new[@]}"})
}

# ---------------------------------------------------------------- GitHub release

RELEASE_ID=""
declare -A PUBLISHED=()
declare -a ASSET_ROWS=()

lookup_release() {
  local out
  if out="$(gh api "repos/${REPO}/releases/tags/${TAG}" --jq .id 2>"$WORK/gh.err")"; then
    RELEASE_ID="$out"
    return 0
  fi
  if grep -qiE 'HTTP 404|not found' "$WORK/gh.err"; then
    RELEASE_ID=""
    return 0
  fi
  echo "::error::could not look up release ${TAG}: $(head -c 300 "$WORK/gh.err")"
  return 1
}

list_assets() { # fills ASSET_ROWS with "id<TAB>name<TAB>created_at", oldest first
  ASSET_ROWS=()
  [[ -n "$RELEASE_ID" ]] || return 0
  local rows
  rows="$(gh api --paginate "repos/${REPO}/releases/${RELEASE_ID}/assets?per_page=100" \
    --jq '.[] | [.id, .name, .created_at] | @tsv')" || return 1
  [[ -z "$rows" ]] || mapfile -t ASSET_ROWS < <(printf '%s\n' "$rows" | sort -t$'\t' -k3,3)
}

load_published() {
  PUBLISHED=()
  lookup_release || return 1
  list_assets || { echo "::error::could not list the assets of ${TAG}"; return 1; }
  local row name
  for row in "${ASSET_ROWS[@]}"; do
    name="$(cut -f2 <<<"$row")"
    PUBLISHED[$name]=1
  done
}

ensure_release() {
  [[ -z "$RELEASE_ID" ]] || return 0
  gh release create "$TAG" --repo "$REPO" --target "$AFTER_SHA" \
    --title "SCIP indexes" --prerelease --latest=false \
    --notes "Machine-built SCIP indexes, one <sha>.json.gz per commit. Built by the scip-index workflow for Agent Team's memory service. Safe to delete: they are rebuilt on demand." \
    >/dev/null
  lookup_release
  [[ -n "$RELEASE_ID" ]] || { echo "::error::release ${TAG} was not created"; return 1; }
}

prune() { # delete the oldest assets beyond MAX_ASSETS, never the ones just uploaded
  list_assets || { echo "::warning::could not list assets to prune"; return 0; }
  local total=${#ASSET_ROWS[@]}
  ((total > MAX_ASSETS)) || return 0
  local excess=$((total - MAX_ASSETS)) row name deleted=0
  for row in "${ASSET_ROWS[@]}"; do
    ((deleted < excess)) || break
    name="$(cut -f2 <<<"$row")"
    [[ -z "${UPLOADED[$name]-}" ]] || continue
    if gh release delete-asset "$TAG" "$name" --repo "$REPO" --yes >/dev/null 2>&1; then
      deleted=$((deleted + 1))
    else
      echo "::warning::could not delete asset ${name}"
    fi
  done
  ((deleted >= excess)) \
    || echo "::warning::${TAG} still holds $((total - deleted)) assets (cap ${MAX_ASSETS}); the rest were uploaded in this run"
  echo "pruned ${deleted} old asset(s)"
}

# ---------------------------------------------------------------- build one commit

WORK=""
declare -a WORKTREES=()
declare -A UPLOADED=()
declare -a OK=() FAILED=() SKIPPED=()

cleanup() {
  local wt
  for wt in ${WORKTREES[@]+"${WORKTREES[@]}"}; do
    git worktree remove --force "$wt" >/dev/null 2>&1 || true
  done
  git worktree prune >/dev/null 2>&1 || true
  [[ -z "$WORK" ]] || rm -rf "$WORK"
}

build_one() { # sha -> $OUT_DIR/<sha>.json.gz, validated
  local sha="$1" wt="$WORK/wt-$1" json="$WORK/$1.json" gz="$OUT_DIR/$1.json.gz"
  git worktree add --detach "$wt" "$sha" >/dev/null 2>&1 || return 1
  WORKTREES+=("$wt")
  (
    cd "$wt"
    scip-python index --cwd "$wt" --project-name "$PROJECT" --project-version 0 \
      --output "$wt/index.scip" --quiet
  ) >/dev/null || return 1
  scip print --json "$wt/index.scip" >"$json" || return 1
  jq -e '(.documents | type) == "array"' "$json" >/dev/null || return 1
  gzip -9 -n <"$json" >"$gz.tmp" || return 1
  gzip -dc "$gz.tmp" | jq -e '(.documents | type) == "array"' >/dev/null || return 1
  mv "$gz.tmp" "$gz"
  git worktree remove --force "$wt" >/dev/null 2>&1 || true
  rm -f "$json"
}

summary() {
  [[ -n "${GITHUB_STEP_SUMMARY-}" ]] || return 0
  {
    echo "### SCIP indexes"
    echo
    if [[ "$DRY_RUN" == "1" ]]; then echo "Dry run: built and checked, nothing published."; fi
    echo "- published or built: ${#OK[@]}"
    echo "- already published: ${#SKIPPED[@]}"
    echo "- failed: ${#FAILED[@]}"
    local sha
    for sha in ${OK[@]+"${OK[@]}"}; do echo "  - \`${sha:0:12}\` ok"; done
    for sha in ${FAILED[@]+"${FAILED[@]}"}; do echo "  - \`${sha:0:12}\` FAILED"; done
  } >>"$GITHUB_STEP_SUMMARY"
}

require_tools() {
  local tool
  for tool in git gzip jq; do
    command -v "$tool" >/dev/null 2>&1 || { echo "scip-index: missing tool: ${tool} (GitHub's Ubuntu runners include it)" >&2; exit 1; }
  done
}

run() {
  require_tools
  validate
  mkdir -p "$OUT_DIR"
  WORK="$(mktemp -d)"
  trap cleanup EXIT
  plan

  if [[ "$DRY_RUN" != "1" ]]; then
    load_published || exit 1
  fi

  local -a todo=()
  local sha
  for sha in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do
    if [[ -n "${PUBLISHED[${sha}.json.gz]-}" ]]; then
      SKIPPED+=("$sha")
    else
      todo+=("$sha")
    fi
  done
  if ((${#todo[@]} > MAX_COMMITS)); then
    echo "::warning::${#todo[@]} commits need an index; building the newest ${MAX_COMMITS} (MAX_COMMITS). Older ones can be built locally with the indexer."
    todo=("${todo[@]: -MAX_COMMITS}")
  fi
  echo "plan: ${#todo[@]} to build, ${#SKIPPED[@]} already published, after=${AFTER_SHA:0:12}"

  for sha in ${todo[@]+"${todo[@]}"}; do
    if ! build_one "$sha"; then
      echo "::error::could not build the index for ${sha:0:12}"
      FAILED+=("$sha")
      continue
    fi
    if [[ "$DRY_RUN" != "1" ]]; then
      if ! ensure_release || ! gh release upload "$TAG" "$OUT_DIR/${sha}.json.gz" --repo "$REPO" --clobber >/dev/null 2>"$WORK/gh.err"; then
        echo "::error::could not publish ${sha:0:12}: $(head -c 300 "$WORK/gh.err" 2>/dev/null)"
        FAILED+=("$sha")
        continue
      fi
      UPLOADED["${sha}.json.gz"]=1
    fi
    OK+=("$sha")
    echo "ok ${sha:0:12}"
  done

  if [[ "$DRY_RUN" != "1" && ${#UPLOADED[@]} -gt 0 ]]; then
    prune
  fi
  summary
  ((${#FAILED[@]} == 0)) || exit 1
}

case "${1-run}" in
  run) run ;;
  install-tools) install_tools ;;
  *) usage; exit 2 ;;
esac
