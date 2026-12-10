#!/usr/bin/env bash
# Build one release tarball for the API hosts. Run OFF-HOST (never on api01/api02): it needs
# pip and a network, and the hosts get no Node, no compiler and no pip.
#
#     bash deploy/bundle.sh
#     VERSION=2026-12-03-r1 bash deploy/bundle.sh
#
# Output: $HOME/work/nginx-console/releases/nginx-console-<version>.tar.gz plus a line in
# SHA256SUMS (for root, /root/work/nginx-console/releases — the same path install.sh expects).
# The tarball is self-contained: src/ (code, static, templates), vendor/ (the hash-pinned wheels),
# migrations/, script/ (the helper and the rename CLI), deploy/ (units, sudoers, admin, backup,
# README). deploy/install.sh turns it into an installation on a host.
set -euo pipefail

REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
VERSION=${VERSION:-$(git -C "${REPO}" rev-parse --short HEAD 2>/dev/null || echo dev)-$(date -u +%Y%m%d-%H%M)}
PYVER=${PYVER:-3.10}
PLATFORM=${PLATFORM:-manylinux2014_x86_64}
BUDGET_MB=${BUDGET_MB:-80}
OUT_DIR=${OUT_DIR:-${HOME:-/tmp}/work/nginx-console/releases}
BUILD=$(mktemp -d "${TMPDIR:-/tmp}/nginx-console-bundle.XXXXXX")
trap 'rm -rf "${BUILD}"' EXIT

STAGE="${BUILD}/nginx-console-${VERSION}"
mkdir -p "${STAGE}"
# The console reports this on the overview, so "version drift" is about the build each host runs
# (the old hard-coded 0.1.0 could never drift).
printf '%s\n' "${VERSION}" > "${STAGE}/VERSION"

echo "bundle: ${VERSION} for cp${PYVER//./} ${PLATFORM}"
[[ -f "${REPO}/deploy/requirements.lock" ]] || {
    echo "bundle: deploy/requirements.lock is missing — run deploy/make-lock.sh" >&2
    exit 2
}

python3 -m pip install --quiet --disable-pip-version-check \
    --target "${STAGE}/vendor" --only-binary=:all: \
    --platform "${PLATFORM}" --python-version "${PYVER}" --implementation cp \
    -r "${REPO}/deploy/requirements.lock"

# src/ carries templates/ and static/ inside the package already.
cp -a "${REPO}/src" "${STAGE}/src"
# db.migrations_dir() looks beside the tree: /opt/nginx-console/migrations on the host.
cp -a "${REPO}/migrations" "${STAGE}/migrations"
cp -a "${REPO}/deploy" "${STAGE}/deploy"
mkdir -p "${STAGE}/script"
cp -a "${REPO}/script/nginx_add_proxy.py"   "${STAGE}/script/"
cp -a "${REPO}/script/nginx_rename_site.py" "${STAGE}/script/"
# certbot's DNS-01 auth hook: install.sh puts it at /usr/local/bin/acme-dns-hook, the path every
# renewal conf records, so a host no longer needs the hook set up by hand before the console.
cp -a "${REPO}/script/acme_dns_hook.py"     "${STAGE}/script/"
# The old bash tool, for `prepare`/`remove` (the helper forwards those two to it).
if [[ -f "${REPO}/reference/legacy-nginx-add-proxy.sh" ]]; then
    cp -a "${REPO}/reference/legacy-nginx-add-proxy.sh" "${STAGE}/script/nginx_add_proxy_legacy.sh"
fi
cp -a "${REPO}/NOTES.md" "${STAGE}/NOTES.md"
find "${STAGE}" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "${STAGE}" -name '*.pyc' -delete
# Deterministic modes: a checkout from a Windows dev box carries 0777, and the tarball is the
# thing an operator may unpack and read. install.sh sets the real modes anyway; this just
# stops a sudoers file or a unit from arriving world-writable.
find "${STAGE}" -type d -exec chmod 0755 {} +
find "${STAGE}" -type f -exec chmod 0644 {} +
chmod 0755 "${STAGE}"/script/*.py
chmod 0755 "${STAGE}/deploy/backup.py" "${STAGE}/deploy/nginx-console-admin" \
           "${STAGE}/deploy/bundle.sh" "${STAGE}/deploy/install.sh" "${STAGE}/deploy/make-lock.sh"

SIZE_MB=$(du -sm "${STAGE}" | cut -f1)
if (( SIZE_MB > BUDGET_MB )); then
    echo "bundle: WARNING ${SIZE_MB} MB is over the ${BUDGET_MB} MB budget" >&2
fi

install -d "${OUT_DIR}"
ARCHIVE="${OUT_DIR}/nginx-console-${VERSION}.tar.gz"
tar -czf "${ARCHIVE}" -C "${BUILD}" "nginx-console-${VERSION}"
chmod 0644 "${ARCHIVE}"
SUM=$(sha256sum "${ARCHIVE}" | cut -d' ' -f1)
printf '%s  %s\n' "${SUM}" "$(basename "${ARCHIVE}")" >> "${OUT_DIR}/SHA256SUMS"
cp -a "${REPO}/NOTES.md" "${OUT_DIR}/NOTES.md"

echo "bundle: ${ARCHIVE}"
echo "bundle: ${SIZE_MB} MB unpacked (budget ${BUDGET_MB} MB), sha256 ${SUM}"
echo "bundle: install with deploy/install.sh ${ARCHIVE}"
