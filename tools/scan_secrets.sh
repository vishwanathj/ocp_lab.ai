#!/bin/sh
# Scans a git repository for secrets with gitleaks and the project's rules (issue #8).
# Runs in the dev container, through `make secrets` (CI) and `make secrets-staged` (the pre-commit hook).
#
#   scan_secrets.sh --staged REPO   what is staged for the next commit, files git treats as binary too
#   scan_secrets.sh REPO            every commit in the history
#
# The pre-commit hook adds --stdin-index (the index comes on standard input, not from REPO) with
# --index-hash HASH, git's hash of the bytes it sends, and --head COMMIT, the full ID of the last
# commit, or none before the first: on a Mac, the container's view of REPO can lag a few seconds
# behind (issue #46).
#
# Exits 0 when gitleaks finished and found nothing, and 1 when it finished and found something,
# printing each finding with the secret redacted: CI logs are public. In every other case it says "scan
# cannot run" and exits 2, because gitleaks itself would often report no leaks and exit 0: git can't
# read the repository or the index; gitleaks logs an error or a fatal error; it exits with any other
# status; or its log doesn't end with its closing line (issue #42).
set -eu

cannot_run() {
    echo "scan_secrets: scan cannot run: $*" >&2
    exit 2
}

staged='' stdin_index='' index_hash='' head=''
while :; do
    case ${1:-} in
        --staged) staged=1 ;;
        --stdin-index) stdin_index=1 ;;
        --head) head=${2:?--head needs a commit ID, or none}; shift ;;
        --index-hash) index_hash=${2:?--index-hash needs the hash of the index}; shift ;;
        *) break ;;
    esac
    shift
done
repo=${1:?usage: scan_secrets.sh [--staged [--stdin-index --index-hash HASH] [--head COMMIT|none]] REPO}
config="$(dirname "$0")/../.gitleaks.toml"
[ -z "$index_hash" ] || [ -n "$stdin_index" ] ||
    cannot_run "--index-hash is the hash of the index on standard input, which needs --stdin-index"

# The checkout is owned by the host user, not this container's user, and git refuses to read a
# repository someone else owns unless it is marked safe. core.fsmonitor only speeds up reading the work
# tree, and a hook set on the host can't run here: git would complain, and the scan stop (issue #42).
# A replace ref (`git replace`) swaps a commit for a stand-in, which could already hold a staged token.
export GIT_NO_REPLACE_OBJECTS=1 GIT_CONFIG_COUNT=2 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*' \
    GIT_CONFIG_KEY_1=core.fsmonitor GIT_CONFIG_VALUE_1=false

git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 ||
    cannot_run "git can't read a repository at $repo (in the container, only the checkout is mounted)"
# The pre-commit hook names the index to scan (git commit -a and git commit <file> use a temporary
# one). git takes a missing index as "everything deleted", so a scan of it would find nothing.
if [ -n "$staged" ] && [ -n "${GIT_INDEX_FILE:-}" ]; then
    case $GIT_INDEX_FILE in /*) index=$GIT_INDEX_FILE ;; *) index=$repo/$GIT_INDEX_FILE ;; esac
    [ -r "$index" ] || cannot_run "can't read the index $GIT_INDEX_FILE"
fi

tmp=$(mktemp -d) || cannot_run "can't create a temporary folder"
trap 'rm -rf "$tmp"' EXIT
log=$tmp/log

# Both scans read `git log -p` output. --text shows the contents of files git treats as binary, which
# gitleaks would otherwise skip, and the rest stops the repository's settings from hiding contents: a
# textconv driver, color.ui=always, log.showRoot=false (issue #34). `git log` runs no external diff
# unless asked; --no-ext-diff makes sure.
read_all="--text --no-textconv --no-ext-diff --no-color --root"
if [ -n "$staged" ]; then
    # git's staged diff, which gitleaks' --pre-commit mode reads, has no --text. So the index becomes a
    # temporary commit on top of HEAD, and the scan reads that one commit. It's written to $tmp, with
    # the repository's objects borrowed read-only, since the container can't write to the checkout.
    objects=$(git -C "$repo" rev-parse --path-format=absolute --git-path objects) ||
        cannot_run "git can't find the repository's objects"
    gitdir=$(git -C "$repo" rev-parse --absolute-git-dir) || cannot_run "git can't find the git folder"
    mkdir "$tmp/objects"
    export GIT_OBJECT_DIRECTORY="$tmp/objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects"
    if [ -n "$stdin_index" ]; then
        cat >"$tmp/index" || cannot_run "can't read the index on standard input"
        [ -s "$tmp/index" ] || cannot_run "the index on standard input is empty"
        # The hook's hash shows these are the bytes it read on the host, damaged or not on the way.
        [ -n "$index_hash" ] || cannot_run "no hash came with the index on standard input"
        [ "$(git -C "$repo" hash-object --stdin <"$tmp/index")" = "$index_hash" ] ||
            cannot_run "the index on standard input doesn't match the hash the hook sent"
    elif [ -e "${index:=$gitdir/index}" ]; then
        cp "$index" "$tmp/index" || cannot_run "can't copy the index $index"
    fi
    # git doesn't check the index's own checksum when it reads it, and reads a cut-short index as the
    # entries before the cut. So the scan checks the checksum, unless git's settings left it blank
    # (zeros), and any message from git while it reads the index means it can't run. Run by hand, a
    # damaged index whose checksum is blank can go unnoticed (see CONTRIBUTING, Secrets).
    if [ -e "$tmp/index" ]; then  # before the first `git add`, there is none
        format=$(git -C "$repo" rev-parse --show-object-format) || cannot_run "git can't tell the hash format"
        case $format in sha1) n=20 ;; *) n=32 ;; esac
        size=$(wc -c <"$tmp/index")
        want=$(tail -c "$n" "$tmp/index" | od -An -v -tx1 | tr -d ' \n')
        case $want in
            *[!0]*) have=$(head -c $((size - n)) "$tmp/index" | "${format}sum" | cut -d' ' -f1) ;;
            # From the hook, its hash already vouches for the bytes. Run by hand, only the repository's
            # config can say: feature.manyFiles turns index.skipHash on, unless it is set.
            *) have=
               if [ -n "$stdin_index" ] || [ "$(git -C "$repo" config --type=bool index.skipHash ||
                       git -C "$repo" config --type=bool feature.manyFiles)" = true ]; then
                   have=$want
               fi ;;
        esac
        [ "$have" = "$want" ] ||
            cannot_run "the index${stdin_index:+ on standard input} is damaged or cut short"
    fi
    failed=
    tree=$(GIT_INDEX_FILE=$tmp/index git -C "$repo" write-tree 2>"$tmp/err") || failed=1
    if [ -n "$failed" ] || [ -s "$tmp/err" ]; then
        cat "$tmp/err" >&2
        cannot_run "git can't read the staged files${stdin_index:+ in the index on standard input} (see above)"
    fi
    # The hook names the last commit, which the container may not see yet; a branch name could be stale.
    case $head in
        "") parent=$(git -C "$repo" rev-parse -q --verify 'HEAD^{commit}') || parent= ;;
        none) parent= ;;
        *) parent=
           if printf '%s\n' "$head" | grep -qxE '[0-9a-f]{40}|[0-9a-f]{64}'; then
               parent=$(git -C "$repo" rev-parse -q --verify "$head^{commit}") || parent=
           fi
           [ -n "$parent" ] || cannot_run "the container can't see the last commit $head; try again" ;;
    esac
    # A name for the temporary commit: the container has no git identity of its own.
    commit=$(GIT_AUTHOR_NAME=scan GIT_AUTHOR_EMAIL=scan@localhost GIT_COMMITTER_NAME=scan \
        GIT_COMMITTER_EMAIL=scan@localhost \
        git -C "$repo" commit-tree ${parent:+-p "$parent"} -m "staged changes" "$tree") ||
        cannot_run "git can't record the staged files as a commit (see above)"
    history="--log-opts=$read_all -1 $commit"
else
    # The full scan also reads merge commits' own changes, which a plain `git log -p` leaves out.
    history="--log-opts=--all --full-history --diff-merges=first-parent $read_all"
fi

# gitleaks reads the changes from git itself. If git complains, gitleaks logs an ERR line, stops
# reading and still exits 0 (or 1, if it found something first), so its log decides: any ERR line means
# part of the changes went unread. Its log goes to stderr, the findings to stdout.
# --platform none: gitleaks would otherwise read the remote's URL to link findings, and log an ERR for
# one it can't parse (an ssh alias, say), though the scan itself is complete. So findings have no
# `Link:` line; their commit, file and line are still printed.
status=0
gitleaks git "$history" --config "$config" --redact --verbose --no-banner \
    --no-color --platform none "$repo" 2>"$log" || status=$?
cat "$log" >&2
# --no-color applies once gitleaks has read its settings; strip colors from anything logged before.
esc=$(printf '\033')
plain=$(sed "s/$esc\[[0-9;]*m//g" "$log")
if printf '%s\n' "$plain" | grep -qE '^[^ ]* (ERR|FTL) '; then
    cannot_run "gitleaks reported an error (see above), so part of the changes may have gone unread"
fi
case $status in
    0|1) ;;
    *) cannot_run "gitleaks stopped with exit status $status (see above)" ;;
esac
# Proof that gitleaks finished: its closing line, always the last in its log. Without it, exit 0 proves
# nothing; with /tmp full, for example, the log can't be written, so no error could be seen either.
# "no leaks found in partial scan" is what gitleaks says when it stopped early, so it doesn't count.
printf '%s\n' "$plain" | tail -n 1 | grep -qE '^[^ ]* (INF no leaks found|WRN leaks found: [0-9]+)$' ||
    cannot_run "gitleaks didn't report that it finished the scan (see above); is /tmp full?"
exit "$status"
