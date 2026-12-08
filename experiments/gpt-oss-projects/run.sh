#!/usr/bin/env bash
# One model's search on zlib and protobuf-c, from this machine, against a model served elsewhere (serve.sh) and
# reached at OQED_LOCAL_URL (default localhost:8000, e.g. through `ssh -L 8000:localhost:8000`). Each model gets
# its own fresh copy of each project, no lock, so their results stay apart:
#   bash experiments/gpt-oss-projects/run.sh <label> <model>      # label: base, trained, ...
# Trick library off (--tricks 0): it holds Muse's wins on these very functions. Both tiers are the same model at
# the effort the RL run trained with (medium). The projects run one after the other: benchmarks need a quiet CPU.
# The whole-program numbers come after, with no model: report.sh.
set -euo pipefail
LABEL=$1
export OQED_LOCAL_MODEL=$2 OQED_LOCAL_KEY=${OQED_LOCAL_KEY:-none}
OQED=$(cd "$(dirname "$0")/../.." && pwd)
HERE=$OQED/experiments/gpt-oss-projects
ROOT=${ROOT:-$HOME/oqed-real}
URL=${OQED_LOCAL_URL:-http://localhost:8000/v1}

setup() {  # <project> <dir>
    [ -d "$2" ] && return
    case $1 in
        zlib)
            git clone -q https://github.com/madler/zlib "$2" && git -C "$2" checkout -q 71747d1
            cp "$OQED/sweep/zlib/oqed.toml" "$2/" ;;
        protobuf-c)
            mkdir -p "$2" && cp -r "$OQED/projects/protobuf_c/." "$2/" && rm -rf "$2/oqed.lock" "$2/.oqed" ;;
    esac
}

until curl -sf "$URL/models" | grep -q "\"$OQED_LOCAL_MODEL\""; do echo "waiting for $OQED_LOCAL_MODEL at $URL"; sleep 20; done
for spec in zlib:3 protobuf-c:6; do
    p=${spec%:*} top=${spec#*:} dir=$ROOT/$p-$LABEL
    setup "$p" "$dir"
    echo "== $p, $LABEL ($OQED_LOCAL_MODEL), top $top"
    status=0
    (cd "$dir" && timeout "${LIMIT:-50m}" uv run --project "$OQED" oqed optimize --unsafe --top "$top" --tricks 0 \
        --volume local --reasoning local --volume-effort medium --reasoning-effort medium 2>&1 | tee -a search.log) \
        || status=$?
    # optimize prints no run id; nothing else writes run logs meanwhile, so it is the newest one.
    id=$(ls -t "$OQED"/runs/*.jsonl | head -1 | xargs basename -s .jsonl)
    if [ "$status" = 124 ]; then  # cut off by LIMIT: lock what the run log holds so far
        echo "== $p, $LABEL: stopped at ${LIMIT:-50m}, locking its winners so far"
        (cd "$dir" && uv run --project "$OQED" oqed optimize --unsafe --from-run "$id" 2>&1 | tee -a search.log) || true
        id="$id (cut at ${LIMIT:-50m})"
    fi
    echo "$p $LABEL $OQED_LOCAL_MODEL ${id:-?}" >> "$HERE/runs.txt"
done
