#!/usr/bin/env bash
# Read a frozen Common candidate. Never attach to a live JVM or reuse its data.
set -euo pipefail
umask 077
root="$(cd "$(dirname "$0")/.." && pwd)"
candidate="$(cd "${1:?candidate directory required}" && pwd -P)"
shift
jar="$candidate/common-tested-class-bytes.jar"
deps="$(cat "$candidate/qualification/dependencies.classpath")"
expected="$(cat "$candidate/jar.sha")"
[[ "$(shasum -a 256 "$jar" | awk '{print $1}')" == "$expected" ]] ||
    { echo "Candidate hash mismatch" >&2; exit 1; }
echo "common_sha256=$expected"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/otc-commit-bench.XXXXXXXX")"
trap 'rm -rf "$scratch"' EXIT
scratch="$(cd "$scratch" && pwd -P)"
mkdir "$scratch/classes"
src="$root/tests/fixtures/performance"
sources=("$src"/Common{Commit,Dependency,WalReopen,Force}Perf.java)
if [[ "${1:-}" == maintenance ]]; then
    sources+=("$src/CommonMaintenancePerf.java")
fi
for mode in "$@"; do
    if [[ "$mode" =~ ^-[2-8]$ ]]; then
        sources+=("$src/CommonLocalBatchPerf.java")
        break
    fi
done
javac -proc:none -cp "$jar:$deps" -d "$scratch/classes" "${sources[@]}"
opts=(-Xms256m -Xmx384m -Dio.netty.eventLoopThreads=2)
mounts=()
case "${1:-}" in
    maintenance)
        [[ $# == 1 && -n "${BENCH_IMAGE:-}" ]] || { echo "Use maintenance alone with BENCH_IMAGE" >&2; exit 2; }
        main=com.app.common.replication.CommonMaintenancePerf
        java -cp "$scratch/classes:$jar:$deps" "$main" "${MAINTENANCE_EVIDENCE:?use independent cold-strict-tails}" "$scratch/p003"
        shift ;;
    reopen|force)
        [[ $# == 1 ]] || { echo "Pass just reopen or force" >&2; exit 2; }
        main=com.app.common.replication.CommonWalReopenPerf
        if [[ "$1" == force ]]; then
            main=com.app.common.replication.CommonForcePerf
            opts+=("-DforceRuns=${FORCE_RUNS:-5000}")
        fi
        shift ;;
    *)
        keys="$(cd "${MAC_DEMO_TEST_RSA_KEYS:?use independent Demo test keys only}" && pwd -P)"
        [[ $# -gt 0 ]] || set -- 1 8 0
        opts+=("-DdependencyChain=${DEPENDENCY_CHAIN:-false}" "-DdelayedReads=${DELAYED_READS:-false}" "-DbatchWaitUs=${BATCH_WAIT_US:-0}" "-DstrictPhases=${STRICT_PHASES:-false}" "-DtraceStalls=${TRACE_STALLS:-false}" "-Dpartitions=${PARTITIONS:-1}" "-Dbytes=${BYTES:-1024}" "-Drate=${RATE:-1000}"
               "-Dcount=${COUNT:-5000}" "-Dwarm=${WARM:-400}")
        main=com.app.common.replication.CommonCommitPerf
        if [[ -n "${BENCH_IMAGE:-}" ]]; then
            for key in a/node.pk8 b/node.pk8 public/CommonHaDemoA.pub.der public/CommonHaDemoB.pub.der; do
                [[ -f "$keys/$key" && ! -L "$keys/$key" ]] || { echo "Missing independent Demo key" >&2; exit 2; }
                mounts+=(--mount "type=bind,src=$keys/$key,dst=/keys/$key,readonly")
            done
            keys=/keys
        fi
        opts+=("-Dotc.demo.existing.keys=$keys") ;;
esac
if [[ -z "${BENCH_IMAGE:-}" ]]; then
    java "${opts[@]}" -cp "$scratch/classes:$jar:$deps" "$main" "$@"
    exit
fi

# Only an explicitly selected local JVM image is eligible. The test runs with
# loopback only. Use an anonymous volume removed by Docker on container exit.
[[ "$BENCH_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Use a trusted local image ID" >&2; exit 2; }
[[ "$(docker image inspect -f '{{.Id}}' "$BENCH_IMAGE")" == "$BENCH_IMAGE" ]]
echo "bench_image=$BENCH_IMAGE"
mkdir "$scratch/lib"
IFS=: read -r -a jars <<<"$deps"
for path in "${jars[@]}"; do
    case "${path##*/}" in
        rocksdbjni*|tools.jar|jconsole.jar|mysql*|clickhouse*|lombok*) continue ;;
        *.jar) [[ ! -f "$path" ]] || cp "$path" "$scratch/lib/" ;;
    esac
done
docker run --rm --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --cpus 4 --memory 768m --pids-limit 128 --tmpfs /tmp:rw,nosuid,size=32m \
    --mount type=volume,destination=/perf-wal,volume-nocopy \
    --mount "type=bind,src=$scratch,dst=/bench,readonly" --mount "type=bind,src=$jar,dst=/common.jar,readonly" \
    ${mounts[@]+"${mounts[@]}"} --entrypoint java "$BENCH_IMAGE" "${opts[@]}" -Djava.io.tmpdir=/perf-wal \
    -cp '/bench/classes:/common.jar:/bench/lib/*' "$main" "$@"
