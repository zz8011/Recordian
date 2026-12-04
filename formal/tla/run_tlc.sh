#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TLA2TOOLS_JAR="${TLA2TOOLS_JAR:-}"

if [[ -z "${TLA2TOOLS_JAR}" ]]; then
    for candidate in \
        "/home/zz8011/.local/share/mise/installs/http-tla2tools/1.7.4/tla2tools.jar" \
        "${HOME}/.local/share/mise/installs/http-tla2tools/"*"/tla2tools.jar" \
        "/usr/share/java/tla2tools.jar" \
        "/opt/tla/tla2tools.jar"; do
        if [[ -f "${candidate}" ]]; then
            TLA2TOOLS_JAR="${candidate}"
            break
        fi
    done
fi

if [[ -z "${TLA2TOOLS_JAR}" || ! -f "${TLA2TOOLS_JAR}" ]]; then
    echo "ERROR: tla2tools.jar not found. Set TLA2TOOLS_JAR=/path/to/tla2tools.jar" >&2
    exit 2
fi

MODE="${1:---verify}"
SPECS=(
    "RecordingController"
    "RealtimeCommitLifecycle"
    "ConfuciusWireProtocol"
    "StreamingCorrection"
    "TrayBackendAgentUI"
    "ContinuousASRRecovery"
    "SettingsDraftPersistence"
)

run_one() {
    local spec="$1"
    local cfg="$2"
    local metadir
    metadir="$(mktemp -d /tmp/tlc-meta-XXXXXX)"
    trap 'rm -rf "${metadir}"' RETURN
    java -XX:+UseParallelGC -cp "${TLA2TOOLS_JAR}" tlc2.TLC \
        -workers auto \
        -cleanup \
        -metadir "${metadir}" \
        -config "${SCRIPT_DIR}/${cfg}" \
        "${SCRIPT_DIR}/${spec}.tla"
}

if [[ "${MODE}" == "--prove-bugs" ]]; then
    echo "=== TLC Bug Counterexample Proof Mode (FixEnabled = FALSE) ==="
    for spec in "${SPECS[@]}"; do
        echo ""
        echo ">>> Checking ${spec} (pre-fix model)..."
        if run_one "${spec}" "${spec}_Buggy.cfg"; then
            echo "ERROR: Expected TLC to find a violation in ${spec}_Buggy.cfg, but it passed!" >&2
            exit 1
        else
            echo "CONFIRMED: TLC found counterexample in pre-fix ${spec}."
        fi
    done
    echo ""
    echo "All ${#SPECS[@]} pre-fix models confirmed with concrete TLC counterexamples."
    exit 0
fi

echo "=== TLC Exhaustive Verification Mode (FixEnabled = TRUE) ==="
for spec in "${SPECS[@]}"; do
    echo ""
    echo ">>> Exhaustively verifying ${spec}..."
    run_one "${spec}" "${spec}.cfg"
done
echo ""
echo "ALL ${#SPECS[@]} TLA+ SPECIFICATIONS VERIFIED WITH 0 VIOLATIONS."
