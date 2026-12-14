#!/usr/bin/env bash
# Staging installation: run main, or main plus open PRs, on the staging server.
#
# Run it on the server, inside the staging checkout (a second installation
# next to production, see docs/process.md). It never touches another
# installation: every check below runs before anything changes, and it only
# ever builds and starts the `iris` service of this checkout's own Compose
# project. It never removes containers, volumes, images or directories, and
# never discards git work.
#
#   ./scripts/staging.sh status
#   ./scripts/staging.sh update [--pr N]... [--ref REF] [--rebuild] [--dry-run]
#   ./scripts/staging.sh rollback [--rebuild] [--dry-run]
#   ./scripts/staging.sh refresh-data --from BACKUP [--dry-run]
#
# `update` checks out REF (default origin/main) detached, merges each PR on
# top in a throwaway commit that is never pushed, and restarts this project's
# container. A merge conflict or a failed build puts the checkout back where it
# was and leaves the running container alone.
#
# The code runs from this checkout, mounted read-only into the container
# (docker-compose.staging-code.yml); the image only supplies the dependencies.
# The image is built again only when they change (Dockerfile, locks, the
# repository's top-level layout), so most updates are a restart, not a build.
# --rebuild builds anyway.
#
# `refresh-data` replaces this installation's data and media with a copy of a
# production backup (an iris-backup-* folder), so staging tests the library as
# it is now. It reads the backup and never the running production. Copies are
# reflinks where the filesystem has them: instant, and no extra space. Staging
# keeps its own identity (key, instance id, certificates, session secret), so
# it never presents itself as production; devices paired with staging pair
# again. The previous data and media are kept as *.before-refresh-*, and the
# backup's identity files as data.production-identity-*.
set -euo pipefail

# `update` moves the checkout, which rewrites this file while bash reads it.
# Run from a private copy instead.
if [ -z "${IRIS_STAGING_REEXEC:-}" ]; then
    copy="$(mktemp "${TMPDIR:-/tmp}/iris-staging.XXXXXX")"
    cp -- "${BASH_SOURCE[0]}" "$copy"
    export IRIS_STAGING_REEXEC=1
    IRIS_STAGING_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
    export IRIS_STAGING_ROOT
    status=0
    bash "$copy" "$@" || status=$?
    rm -f -- "$copy"
    exit "$status"
fi

cd "$IRIS_STAGING_ROOT"

die() { echo "staging: $*" >&2; exit 1; }
say() { echo "staging: $*"; }

usage() {
    sed -n '2,/^set -euo/p' "$0" | sed -n 's/^# \{0,1\}//p' | sed '/^set -euo/d'
}

env_value() {
    [ -f .env ] || return 0
    sed -n "s/^$1=//p" .env | tail -n 1
}

# What compose reads from the environment. sudo resets the environment, so
# these are handed over explicitly; without that the code mounts, the image
# key and the commit never reached Compose on a server where Docker needs sudo.
forwarded_env=(TZ COMPOSE_FILE IRIS_COMMIT IRIS_STAGING_DEPS_KEY)

# Docker, with sudo only when the user cannot reach the daemon directly.
docker_cmd() {
    if [ -n "${IRIS_STAGING_DOCKER:-}" ]; then
        # shellcheck disable=SC2086
        $IRIS_STAGING_DOCKER "$@"
    elif docker info >/dev/null 2>&1; then
        docker "$@"
    else
        local name assignments=()
        for name in "${forwarded_env[@]}"; do
            [ -n "${!name+set}" ] && assignments+=("$name=${!name}")
        done
        sudo -n env "${assignments[@]}" docker "$@"
    fi
}

project=""
host_timezone() {
    # The IANA name (America/Sao_Paulo), however this host records it.
    local zone=""
    if command -v timedatectl >/dev/null 2>&1; then
        zone="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
    fi
    if [ -z "$zone" ] && [ -L /etc/localtime ]; then
        zone="$(readlink /etc/localtime | sed -n 's#.*/zoneinfo/##p')"
    fi
    printf '%s' "$zone"
}

# The installation's own Compose files (COMPOSE_FILE in .env, or Compose's
# default pair), plus the code mounts when this checkout has them; an older
# commit without the file runs the code baked into its image.
code_overlay="docker-compose.staging-code.yml"
compose_files() {
    local files
    files="$(env_value COMPOSE_FILE)"
    if [ -z "$files" ]; then
        files="docker-compose.yml"
        [ -f docker-compose.override.yml ] && files="$files:docker-compose.override.yml"
    fi
    [ -f "$code_overlay" ] && files="$files:$code_overlay"
    printf '%s' "$files"
}

# The container runs in the host's time zone, as production does; a TZ in
# this checkout's .env wins. IRIS_COMMIT is the checkout's, since that is the
# code that runs.
compose() {
    local zone
    zone="$(env_value TZ)"
    [ -n "$zone" ] || zone="$(host_timezone)"
    TZ="${zone:-UTC}" COMPOSE_FILE="$(compose_files)" \
        IRIS_COMMIT="${IRIS_COMMIT:-$(git rev-parse --short HEAD)}" \
        docker_cmd compose -p "$project" "$@"
}

# What the image has to be rebuilt for: everything the code mounts do not
# cover. A new top-level entry counts too, since it would not be mounted.
deps_key() {
    {
        compose_files; echo
        git ls-tree HEAD -- Dockerfile .dockerignore requirements.txt requirements-cuda.txt \
            scripts/check_deps.py "$code_overlay"
        git ls-tree --name-only HEAD
    } | sha256sum | cut -c1-16
}

# The key the current image was built with; empty when it has none.
image_key() {
    local image
    image="$(compose config --format json | python3 -c '
import json, sys
print(json.load(sys.stdin)["services"]["iris"].get("image", ""))
')" || return 0
    [ -n "$image" ] || return 0
    docker_cmd image inspect --format '{{ index .Config.Labels "iris.staging.deps" }}' "$image" \
        2>/dev/null || true
}

# --- Guards: nothing changes before every one of these passes. -------------

guard_project() {
    project="$(env_value COMPOSE_PROJECT_NAME)"
    [ -n "$project" ] || die "COMPOSE_PROJECT_NAME is not set in .env; refusing (it would default to the production project)."
    case "$project" in
        *staging*) ;;
        *) die "COMPOSE_PROJECT_NAME=$project does not look like staging (it must contain \"staging\"); refusing." ;;
    esac
}

guard_clean_checkout() {
    local changes
    changes="$(git status --porcelain --untracked-files=no)"
    [ -z "$changes" ] || die "tracked files have local changes; commit or move them first:
$changes"
}

# The bind-mount sources of this project's iris service, as "target<TAB>source".
own_mounts() {
    compose config --format json | python3 -c '
import json, sys
service = json.load(sys.stdin)["services"]["iris"]
for volume in service.get("volumes", []):
    if volume.get("type") == "bind":
        print(volume["target"] + "\t" + volume["source"])
'
}

own_port() {
    compose config --format json | python3 -c '
import json, sys
for port in json.load(sys.stdin)["services"]["iris"].get("ports", []):
    print(port.get("published", ""))
'
}

# Containers of every other Compose project (or of none), one id per line.
foreign_containers() {
    docker_cmd ps -a --format '{{.ID}}	{{.Label "com.docker.compose.project"}}' \
        | awk -F '\t' -v own="$project" '$2 != own { print $1 }'
}

guard_isolation() {
    local mounts sources id foreign target source port
    mounts="$(own_mounts)" || die "could not read this project's Compose configuration."
    for target in /app/data /app/media; do
        grep -q "^$target	" <<<"$mounts" \
            || die "$target is not bind-mounted to a host directory; refusing to guess where the data lives."
    done
    foreign="$(foreign_containers)"
    # Every other container's mounts in one call, as "id<TAB>source": one
    # inspect per container and mount took most of a minute on a busy host.
    sources=""
    if [ -n "$foreign" ]; then
        # shellcheck disable=SC2086
        sources="$(docker_cmd inspect --format '{{$id := .Id}}{{range .Mounts}}{{$id}}	{{.Source}}{{"\n"}}{{end}}' $foreign)" \
            || die "could not inspect the other containers on this host."
    fi
    while IFS=$'\t' read -r target source; do
        [ -n "$source" ] || continue
        id="$(awk -F '\t' -v source="$source" '$2 == source { print substr($1, 1, 12); exit }' <<<"$sources")"
        [ -z "$id" ] || die "$source ($target) is also mounted by container $id of another installation; refusing."
    done <<<"$mounts"
    for port in $(own_port); do
        [ -n "$port" ] || continue
        if docker_cmd ps --format '{{.Label "com.docker.compose.project"}}	{{.Ports}}' \
            | awk -F '\t' -v own="$project" '$1 != own { print $2 }' | grep -Eq "[:]$port->"; then
            die "port $port is published by another installation; refusing."
        fi
    done
}

guard_all() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required to read the Compose configuration."
    guard_project
    guard_clean_checkout
    guard_isolation
}

# --- Deploy. ----------------------------------------------------------------

# The previous deployment, kept as a ref: an integration commit is on no
# branch, and a plain note of its hash would not stop git from pruning it.
previous_ref="refs/staging/previous"

restore_checkout() {
    git merge --abort >/dev/null 2>&1 || true
    git checkout -q --detach "$1"
}

wait_for_health() {
    local bind port url
    bind="$(env_value IRIS_BIND)"; port="$(env_value IRIS_PORT)"
    url="http://${bind:-127.0.0.1}:${port:-8501}/healthz"
    for _ in $(seq 1 60); do
        if curl -fsS -m 3 "$url" >/dev/null 2>&1; then
            say "healthy: $(curl -fsS -m 3 "$url")"
            return 0
        fi
        sleep 2
    done
    return 1
}

deploy() {
    local ref="$1" dry_run="$2" rebuild="$3"; shift 3
    local prs=("$@") previous pr key
    guard_all
    previous="$(git rev-parse HEAD)"
    git fetch -q origin main
    for pr in "${prs[@]}"; do
        git fetch -q origin "pull/$pr/head:refs/staging/pr-$pr" || die "could not fetch PR #$pr."
    done
    git rev-parse --quiet --verify "$ref^{commit}" >/dev/null || die "unknown ref: $ref"
    say "project $project: $(git rev-parse --short "$ref") ($ref)${prs[*]:+ + PR ${prs[*]}}"
    if [ "$dry_run" = 1 ]; then
        say "dry run: checks passed; would check out $ref, merge ${prs[*]:-nothing}, build the image if its dependencies changed and restart only $project/iris."
        return 0
    fi

    git checkout -q --detach "$ref"
    for pr in "${prs[@]}"; do
        if ! git -c user.name="Iris staging" -c user.email="staging@localhost" \
            merge -q --no-ff --no-edit "refs/staging/pr-$pr" >/dev/null 2>&1; then
            restore_checkout "$previous"
            die "PR #$pr does not merge cleanly onto $ref; nothing was changed."
        fi
    done

    key="$(deps_key)"
    if [ "$rebuild" = 0 ] && [ -f "$code_overlay" ] && [ "$(image_key)" = "$key" ]; then
        say "dependencies unchanged: no image build, the code is mounted from this checkout."
    elif ! IRIS_STAGING_DEPS_KEY="$key" compose build iris; then
        restore_checkout "$previous"
        die "build failed; the checkout is back on $(git rev-parse --short "$previous") and the running container was not touched."
    fi
    git update-ref "$previous_ref" "$previous"
    compose up -d --no-build iris
    if wait_for_health; then
        say "running $(git rev-parse --short HEAD); previous was $(git rev-parse --short "$previous") (./scripts/staging.sh rollback)."
    else
        die "not healthy after 2 minutes; see: docker compose -p $project logs iris. To go back: ./scripts/staging.sh rollback"
    fi
}

# Staging's own identity, carried over every refresh: what makes it a server
# of its own rather than a second production.
identity_files=(identity_key.pem instance_id secret_key tls)

mount_source() {
    own_mounts | awk -F '\t' -v target="$1" '$1 == target { print $2 }'
}

# Once `server.sh harden` ran, data and backups belong to the service users
# (iris for production, iris-staging here), not to whoever runs this script.
# Then the file work goes through sudo and the copies are handed to
# staging's own user at the end.
priv=()
as_owner() {
    if [ "${#priv[@]}" -eq 0 ]; then "$@"; else "${priv[@]}" "$@"; fi
}

refresh_data() {
    local backup="$1" dry_run="$2"
    local data media stamp name live fresh item owner
    guard_all
    [ -n "$backup" ] || die "refresh-data needs --from <iris-backup-* folder>."
    [ -f "$backup/manifest.json" ] && [ -d "$backup/data" ] || die "$backup is not an Iris backup (no manifest.json and data/)."
    backup="$(cd -- "$backup" && pwd)"
    data="$(mount_source /app/data)"
    media="$(mount_source /app/media)"
    [ -d "$data" ] && [ -d "$media" ] || die "staging's data ($data) or media ($media) folder is missing."
    if [ ! -O "$data" ] || [ ! -r "$backup/data" ] || [ ! -x "$backup/data" ]; then
        # shellcheck disable=SC2206
        priv=(${IRIS_STAGING_SUDO:-sudo -n})
    fi
    owner="$(stat -c %u:%g -- "$data")"
    for live in "$data" "$media"; do
        case "$backup/" in "$live"/*) die "the backup is inside staging's own $live; refusing." ;; esac
        # The new copy is built next to the live folder and renamed into place.
        as_owner test -w "$(dirname -- "$live")" || die "cannot create folders in $(dirname -- "$live"), where the new copy goes next to $live; give $(id -un) write access there first."
    done
    say "checking $backup (reads every file; a large library takes a while)."
    as_owner python3 -m core.library.instance_backup verify "$backup" >/dev/null || die "$backup failed verification; nothing was changed."
    if [ "$dry_run" = 1 ]; then
        say "dry run: checks passed; would copy $backup into $data and $media, keep staging's identity and restart only $project/iris."
        return 0
    fi

    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    for name in data media; do
        live="$data"; [ "$name" = media ] && live="$media"
        fresh="$live.refreshing-$stamp"
        as_owner mkdir -m 700 "$fresh"
        if as_owner test -d "$backup/$name"; then
            # Backup files are read-only links; the copies must be writable.
            as_owner cp -a --reflink=auto "$backup/$name/." "$fresh/" \
                || die "copying $backup/$name failed; staging is unchanged (partial copy left in $fresh)."
            as_owner chmod -R u+w "$fresh"
        fi
    done
    # On a backup disk without reflink the databases live beside the snapshots
    # as a full copy plus page deltas, not in the tree just copied.
    as_owner python3 -m core.library.instance_backup databases "$backup" \
        --target data="$data.refreshing-$stamp" --target media="$media.refreshing-$stamp" >/dev/null \
        || die "rebuilding the databases of $backup failed; staging is unchanged (partial copy left in *.refreshing-$stamp)."
    # Production's identity goes aside, always: left in place, its local CA
    # key would sign staging's certificate, which computers that trust
    # production would then accept.
    as_owner mkdir -m 700 "$data.production-identity-$stamp"
    for item in "${identity_files[@]}"; do
        if as_owner test -e "$data.refreshing-$stamp/$item"; then
            as_owner mv -- "$data.refreshing-$stamp/$item" "$data.production-identity-$stamp/$item"
        fi
        if as_owner test -e "$data/$item"; then
            as_owner cp -a -- "$data/$item" "$data.refreshing-$stamp/$item"
        fi
    done
    if [ "${#priv[@]}" -gt 0 ]; then
        # The copies carry production's owner; staging's container runs as its own user.
        for live in "$data" "$media"; do
            as_owner chown -R "$owner" "$live.refreshing-$stamp"
        done
        as_owner chown -R "$owner" "$data.production-identity-$stamp"
    fi

    compose stop iris
    for live in "$data" "$media"; do
        as_owner mv -- "$live" "$live.before-refresh-$stamp"
        as_owner mv -- "$live.refreshing-$stamp" "$live"
    done
    compose up -d --no-build iris
    if wait_for_health; then
        say "data and media now come from $(basename "$backup"); previous ones kept as *.before-refresh-$stamp."
    else
        die "not healthy after 2 minutes; the previous data is in *.before-refresh-$stamp. See: docker compose -p $project logs iris"
    fi
}

show_status() {
    guard_project
    say "project:  $project"
    say "checkout: $(git log -1 --format='%h %s')"
    local merges
    merges="$(git log --merges --format='  %s' origin/main..HEAD 2>/dev/null || true)"
    [ -z "$merges" ] || printf 'staging: merged on top of main:\n%s\n' "$merges"
    if git rev-parse --quiet --verify "$previous_ref" >/dev/null; then
        say "previous: $(git log -1 --format='%h %s' "$previous_ref")"
    fi
    compose ps iris || true
    own_mounts 2>/dev/null | sed 's/^/staging: mount /' || true
}

command="${1:-}"
[ -n "$command" ] && shift
ref="origin/main"; dry_run=0; rebuild=0; prs=(); backup=""
while [ $# -gt 0 ]; do
    case "$1" in
        --from) [ $# -ge 2 ] || die "--from needs a backup folder"; backup="$2"; shift 2 ;;
        --pr) [ $# -ge 2 ] || die "--pr needs a number"; [[ "$2" =~ ^[0-9]+$ ]] || die "--pr takes a PR number, not '$2'"; prs+=("$2"); shift 2 ;;
        --ref) [ $# -ge 2 ] || die "--ref needs a value"; ref="$2"; shift 2 ;;
        --dry-run) dry_run=1; shift ;;
        --rebuild) rebuild=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

case "$command" in
    status) show_status ;;
    update) deploy "$ref" "$dry_run" "$rebuild" "${prs[@]}" ;;
    rollback)
        git rev-parse --quiet --verify "$previous_ref" >/dev/null || die "no previous deployment recorded."
        [ "${#prs[@]}" -eq 0 ] || die "rollback takes no --pr"
        deploy "$(git rev-parse "$previous_ref")" "$dry_run" "$rebuild"
        ;;
    refresh-data)
        [ "${#prs[@]}" -eq 0 ] || die "refresh-data takes no --pr"
        refresh_data "$backup" "$dry_run"
        ;;
    ""|-h|--help|help) usage ;;
    *) die "unknown command: $command (status, update, rollback, refresh-data)" ;;
esac
