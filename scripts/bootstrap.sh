#!/usr/bin/env bash
# Turnkey idempotent bootstrapper for Google AI Ultra Maximizer (Fleet-Hub v3.0)
# Usage: ./scripts/bootstrap.sh [--minimal | --with-wheels | --with-skills | --all] [--start-service]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
WORKSPACE_ROOT="${FLEET_WORKSPACE_ROOT:-}"
if [ -z "${WORKSPACE_ROOT}" ]; then
  if [ "${REPO_ROOT%/*/*}" != "${REPO_ROOT}" ] && [ "$(basename "$(dirname "${REPO_ROOT}")")" = "tools" ]; then
    WORKSPACE_ROOT="$(dirname "$(dirname "${REPO_ROOT}")")"
  else
    WORKSPACE_ROOT="${HOME}/workspace"
  fi
fi

WITH_WHEELS=0
WITH_SKILLS=0
START_SERVICE=0
ALLOW_UNPINNED=0

AGY_LENS_REF="${AGY_LENS_REF:-34d70e7f66d197be57526c8e536002f1f60bcfc1}"
MATTPOCOCK_SKILLS_REF="${MATTPOCOCK_SKILLS_REF:-fe3b143d813e0d9f0b22531e4e4c5f239745d643}"
AGENT_DESKTOP_REPO_REF="${AGENT_DESKTOP_REPO_REF:-43d839c169979447d3f2773193fc99e41ee7fcde}"
AGENT_DESKTOP_NPM_VERSION="${AGENT_DESKTOP_NPM_VERSION:-1.4.0}"
ANTIGRAVITY_USAGE_NPM_VERSION="${ANTIGRAVITY_USAGE_NPM_VERSION:-0.2.9}"
APPRISE_VERSION="${APPRISE_VERSION:-2.3.0}"

for arg in "$@"; do
  case "$arg" in
    --minimal)
      WITH_WHEELS=0
      WITH_SKILLS=0
      ;;
    --with-wheels)
      WITH_WHEELS=1
      ;;
    --with-skills)
      WITH_SKILLS=1
      ;;
    --all)
      WITH_WHEELS=1
      WITH_SKILLS=1
      ;;
    --allow-unpinned)
      ALLOW_UNPINNED=1
      ;;
    --start-service)
      START_SERVICE=1
      ;;
    -h|--help)
      cat <<'EOF'
Google AI Ultra Maximizer (Fleet-Hub) Bootstrapper

Usage:
  ./scripts/bootstrap.sh [options]

Options:
  --minimal         Install core CLI (`ultra` / `fleet`) + initialize config only (default)
  --with-wheels     Also install pinned open-source wheels (`agy-lens`, `agent-desktop`, `antigravity-usage`, `apprise`)
  --with-skills     Also install pinned `mattpocock/skills`, `agent-desktop`, `ultra-quota-advisor`, and `gemini-web-research` into ~/.agents/skills
  --all             Equivalent to `--with-wheels --with-skills`
  --allow-unpinned  Allow unpinned branch/tag refs or `latest` package versions when overriding pins
  --start-service   Install and start the background daemon (`launchd` on macOS, `systemd --user` on Linux)
  -h, --help        Show this help message
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (use --help)" >&2
      exit 1
      ;;
  esac
done

validate_git_pin() {
  local label="$1"
  local ref="$2"
  if [ -z "${ref}" ]; then
    echo "Error: ${label} git ref must not be empty." >&2
    exit 1
  fi
  if [ "${ALLOW_UNPINNED}" -ne 1 ] && [[ ! "${ref}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Error: unpinned git ref for ${label} ('${ref}'). Provide a 40-char SHA or pass --allow-unpinned." >&2
    exit 1
  fi
}

validate_pkg_pin() {
  local label="$1"
  local ver="$2"
  if [ -z "${ver}" ]; then
    echo "Error: ${label} version must not be empty." >&2
    exit 1
  fi
  if [ "${ALLOW_UNPINNED}" -ne 1 ] && [ "${ver}" = "latest" ]; then
    echo "Error: unpinned package version for ${label} ('${ver}'). Pin an exact version or pass --allow-unpinned." >&2
    exit 1
  fi
}

clone_pinned() {
  local repo_url="$1"
  local dest="$2"
  local ref="$3"
  local sparse_path="${4:-}"
  if [ ! -d "${dest}/.git" ]; then
    rm -rf "${dest}"
    mkdir -p "${dest}"
    git -C "${dest}" init -q
    git -C "${dest}" remote add origin "${repo_url}"
    if [ -n "${sparse_path}" ]; then
      git -C "${dest}" sparse-checkout init --cone
      git -C "${dest}" sparse-checkout set "${sparse_path}"
    fi
  elif [ -n "${sparse_path}" ]; then
    git -C "${dest}" sparse-checkout init --cone >/dev/null 2>&1 || true
    git -C "${dest}" sparse-checkout set "${sparse_path}"
  fi
  if [ "${ALLOW_UNPINNED}" -eq 1 ] && [ "${ref}" = "HEAD" ]; then
    git -C "${dest}" fetch --depth 1 origin HEAD
    git -C "${dest}" checkout -q --detach FETCH_HEAD
    return 0
  fi
  git -C "${dest}" fetch --depth 1 origin "${ref}"
  if [[ "${ref}" =~ ^[0-9a-f]{40}$ ]]; then
    git -C "${dest}" checkout -q --detach "${ref}"
    local actual_sha
    actual_sha="$(git -C "${dest}" rev-parse HEAD)"
    if [ "${actual_sha}" != "${ref}" ]; then
      echo "Error: expected SHA ${ref} in ${dest}, got ${actual_sha}" >&2
      exit 1
    fi
  else
    git -C "${dest}" checkout -q --detach FETCH_HEAD
  fi
}

if [ "${WITH_WHEELS}" -eq 1 ]; then
  validate_git_pin "AGY_LENS_REF" "${AGY_LENS_REF}"
  validate_pkg_pin "AGENT_DESKTOP_NPM_VERSION" "${AGENT_DESKTOP_NPM_VERSION}"
  validate_pkg_pin "ANTIGRAVITY_USAGE_NPM_VERSION" "${ANTIGRAVITY_USAGE_NPM_VERSION}"
  validate_pkg_pin "APPRISE_VERSION" "${APPRISE_VERSION}"
fi
if [ "${WITH_SKILLS}" -eq 1 ]; then
  validate_git_pin "MATTPOCOCK_SKILLS_REF" "${MATTPOCOCK_SKILLS_REF}"
  validate_git_pin "AGENT_DESKTOP_REPO_REF" "${AGENT_DESKTOP_REPO_REF}"
fi

echo "==> Checking prerequisites (Python >= 3.9, git)..."
if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (>= 3.9)." >&2
  exit 1
fi
python3 - <<'PY'
import sys
if sys.version_info < (3, 9):
    raise SystemExit(f"Python >= 3.9 required, found {sys.version}")
print(f"    Python {sys.version.split()[0]} OK")
PY

command -v git >/dev/null 2>&1 || { echo "Error: git is required." >&2; exit 1; }

echo "==> Linking CLI binaries ('ultra' and 'fleet') into ${BIN_DIR}..."
mkdir -p "${BIN_DIR}"
chmod +x "${REPO_ROOT}/bin/fleet"
ln -sf "${REPO_ROOT}/bin/fleet" "${BIN_DIR}/ultra"
ln -sf "${REPO_ROOT}/bin/fleet" "${BIN_DIR}/fleet"

export FLEET_WORKSPACE_ROOT="${WORKSPACE_ROOT}"
echo "==> Initializing workspace & config (${WORKSPACE_ROOT})..."
"${BIN_DIR}/ultra" init

if [ "${WITH_WHEELS}" -eq 1 ]; then
  echo "==> Installing pinned open-source wheels..."
  VENDOR_DIR="${WORKSPACE_ROOT}/tools/vendor"
  NPM_PREFIX="${WORKSPACE_ROOT}/tools/npm-global"
  mkdir -p "${VENDOR_DIR}" "${NPM_PREFIX}"

  echo "  -> Fetching Aoike123/agy-lens (${AGY_LENS_REF})..."
  clone_pinned "https://github.com/Aoike123/agy-lens.git" "${VENDOR_DIR}/agy-lens" "${AGY_LENS_REF}"
  if [ -d "${VENDOR_DIR}/agy-lens" ]; then
    mkdir -p "${HOME}/.gemini/config/plugins"
    ln -sfn "${VENDOR_DIR}/agy-lens" "${HOME}/.gemini/config/plugins/agy-lens"
    chmod +x "${VENDOR_DIR}/agy-lens/bin/cli.mjs"
    ln -sf "${VENDOR_DIR}/agy-lens/bin/cli.mjs" "${BIN_DIR}/agy-lens"
  fi

  if command -v npm >/dev/null 2>&1; then
    echo "  -> Installing vercel-labs/agent-desktop@${AGENT_DESKTOP_NPM_VERSION} and antigravity-usage@${ANTIGRAVITY_USAGE_NPM_VERSION} via npm..."
    NPM_EXTRA_ARGS=()
    if npm install --help 2>&1 | grep -q -- '--allow-scripts'; then
      NPM_EXTRA_ARGS+=(--allow-scripts=agent-desktop)
    fi
    npm install -g --prefix "${NPM_PREFIX}" ${NPM_EXTRA_ARGS[@]+"${NPM_EXTRA_ARGS[@]}"} \
      "agent-desktop@${AGENT_DESKTOP_NPM_VERSION}" \
      "antigravity-usage@${ANTIGRAVITY_USAGE_NPM_VERSION}" || \
      echo "  [warn] npm wheel installation failed."
    [ -x "${NPM_PREFIX}/bin/agent-desktop" ] && ln -sf "${NPM_PREFIX}/bin/agent-desktop" "${BIN_DIR}/agent-desktop"
    [ -x "${NPM_PREFIX}/bin/antigravity-usage" ] && ln -sf "${NPM_PREFIX}/bin/antigravity-usage" "${BIN_DIR}/antigravity-usage"
  else
    echo "  [skip] npm not found; install Node.js >= 18 to install agent-desktop and antigravity-usage."
  fi

  APPRISE_SPEC="apprise==${APPRISE_VERSION}"
  if [ "${APPRISE_VERSION}" = "latest" ]; then
    APPRISE_SPEC="apprise"
  fi
  if command -v uv >/dev/null 2>&1; then
    echo "  -> Installing caronc/apprise (${APPRISE_SPEC}) via uv..."
    uv tool install --upgrade "${APPRISE_SPEC}" || true
  elif command -v pip3 >/dev/null 2>&1; then
    echo "  -> Installing caronc/apprise (${APPRISE_SPEC}) via pip3 --user..."
    pip3 install --user "${APPRISE_SPEC}" || true
  fi
fi

if [ "${WITH_SKILLS}" -eq 1 ]; then
  echo "==> Installing pinned mattpocock/skills + agent-desktop skills..."
  VENDOR_DIR="${WORKSPACE_ROOT}/tools/vendor"
  SKILLS_TARGET="${HOME}/.agents/skills"
  mkdir -p "${VENDOR_DIR}" "${SKILLS_TARGET}"

  echo "  -> Fetching mattpocock/skills (${MATTPOCOCK_SKILLS_REF})..."
  clone_pinned "https://github.com/mattpocock/skills.git" "${VENDOR_DIR}/mattpocock-skills" "${MATTPOCOCK_SKILLS_REF}"
  if [ -d "${VENDOR_DIR}/mattpocock-skills/skills" ]; then
    for rel in \
      engineering/codebase-design \
      engineering/diagnosing-bugs \
      engineering/tdd \
      engineering/domain-modeling \
      engineering/code-review \
      engineering/prototype \
      engineering/grill-with-docs \
      engineering/improve-codebase-architecture \
      engineering/to-spec \
      engineering/to-tickets \
      engineering/implement-spec \
      engineering/retro \
      productivity/writing-for-agents \
      productivity/handoff \
      in-progress/software-factory \
      in-progress/chief-of-staff
    do
      src="${VENDOR_DIR}/mattpocock-skills/skills/${rel}"
      name="$(basename "${rel}")"
      if [ -d "${src}" ]; then
        rm -rf "${SKILLS_TARGET:?}/${name}"
        cp -R "${src}" "${SKILLS_TARGET}/${name}"
      fi
    done
  fi

  echo "  -> Fetching vercel-labs/agent-desktop skills (${AGENT_DESKTOP_REPO_REF})..."
  clone_pinned "https://github.com/vercel-labs/agent-desktop.git" "${VENDOR_DIR}/agent-desktop-repo" "${AGENT_DESKTOP_REPO_REF}" "skills"
  if [ -d "${VENDOR_DIR}/agent-desktop-repo/skills" ]; then
    for name in agent-desktop agent-desktop-macos; do
      src="${VENDOR_DIR}/agent-desktop-repo/skills/${name}"
      if [ -d "${src}" ]; then
        rm -rf "${SKILLS_TARGET:?}/${name}"
        cp -R "${src}" "${SKILLS_TARGET}/${name}"
      fi
    done
  fi

  for skill_name in ultra-quota-advisor gemini-web-research; do
    if [ -d "${REPO_ROOT}/skills/${skill_name}" ]; then
      rm -rf "${SKILLS_TARGET}/${skill_name}"
      cp -R "${REPO_ROOT}/skills/${skill_name}" "${SKILLS_TARGET}/${skill_name}"
    fi
  done

  if [ -f "${HOME}/.gemini/config/skills.json" ]; then
    python3 - <<'PY'
import json
from pathlib import Path
p = Path.home() / ".gemini" / "config" / "skills.json"
data = json.loads(p.read_text(encoding="utf-8"))
wanted = [
    "codebase-design", "diagnosing-bugs", "tdd", "domain-modeling", "code-review",
    "prototype", "grill-with-docs", "improve-codebase-architecture", "to-spec",
    "to-tickets", "implement-spec", "retro", "writing-for-agents", "handoff",
    "software-factory", "chief-of-staff", "agent-desktop", "agent-desktop-macos",
    "ultra-quota-advisor", "gemini-web-research",
]
target_dir = str(Path.home() / ".agents" / "skills")
for entry in data.get("entries", []):
    if entry.get("path") == target_dir and isinstance(entry.get("include_only"), list):
        for w in wanted:
            if w not in entry["include_only"]:
                entry["include_only"].append(w)
p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print("    Updated ~/.gemini/config/skills.json allowlist.")
PY
  fi
fi

if [ "${START_SERVICE}" -eq 1 ]; then
  echo "==> Installing and starting background daemon..."
  "${BIN_DIR}/ultra" service install
fi

echo "==> Running doctor check..."
"${BIN_DIR}/ultra" doctor
echo ""
echo "Done! Next steps:"
echo "  1. Start foreground cockpit: ultra daemon (then open http://127.0.0.1:7788)"
echo "  2. Or run in background   : ultra service install"
echo '  3. Calibrate Cloud credit : Click '\''Settings / Calibrate'\'' in the web cockpit ($10 / $40 / $50 / $100)'
echo "  4. Add '${BIN_DIR}' to your shell PATH if not already present."
