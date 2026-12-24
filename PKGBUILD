# Maintainer: Old-Pussy <https://github.com/Old-Pussy>
#
# Local build from a cloned repository:
#   makepkg -si
#
# For AUR / GitHub release tarballs, replace `source` with:
#   source=("${pkgname}-${pkgver}.tar.gz::${url}/archive/refs/tags/v${pkgver}.tar.gz")
# and regenerate checksums with `updpkgsums`.

pkgname=lgtv-auto
pkgver=1.1.2
pkgrel=1
pkgdesc='Linux systemd & hotkey power/input automation for LG webOS TVs over encrypted IP Control'
arch=('any')
url='https://github.com/Old-Pussy/lgtv-auto'
license=('LicenseRef-MITNC-1.0')
depends=(
    'python'
    'python-cryptography'
    'python-gobject'
    'systemd'
)
optdepends=(
    'iputils: fast ICMP gateway reachability check after resume (TCP fallback used if absent)'
)
backup=('etc/lgtv-auto.conf')
install='lgtv-auto.install'
source=(
    'lgtv_auto.py'
    'lgtv-auto.conf.example'
    'lgtv-auto.service'
    'LICENSE'
    'README.md'
    'README.zh-CN.md'
)
sha256sums=(
    'SKIP'
    'SKIP'
    'SKIP'
    'SKIP'
    'SKIP'
    'SKIP'
)

package() {
    install -Dm755 "${srcdir}/lgtv_auto.py" "${pkgdir}/usr/lib/${pkgname}/lgtv_auto.py"
    install -dm755 "${pkgdir}/usr/bin"
    ln -s "/usr/lib/${pkgname}/lgtv_auto.py" "${pkgdir}/usr/bin/${pkgname}"

    # Default config with 0640 permissions; preserved across upgrades via backup=()
    install -Dm640 "${srcdir}/lgtv-auto.conf.example" "${pkgdir}/etc/${pkgname}.conf"

    # Systemd service pointing to /usr/lib/lgtv-auto/lgtv_auto.py
    install -dm755 "${pkgdir}/usr/lib/systemd/system"
    sed 's|/usr/local/lib/lgtv-auto/lgtv_auto.py|/usr/lib/lgtv-auto/lgtv_auto.py|g' \
        "${srcdir}/lgtv-auto.service" \
        > "${pkgdir}/usr/lib/systemd/system/${pkgname}.service"
    chmod 644 "${pkgdir}/usr/lib/systemd/system/${pkgname}.service"

    # Docs and custom license
    install -Dm644 "${srcdir}/lgtv-auto.conf.example" "${pkgdir}/usr/share/doc/${pkgname}/lgtv-auto.conf.example"
    install -Dm644 "${srcdir}/README.md" "${pkgdir}/usr/share/doc/${pkgname}/README.md"
    install -Dm644 "${srcdir}/README.zh-CN.md" "${pkgdir}/usr/share/doc/${pkgname}/README.zh-CN.md"
    for img in workflow-en.png workflow-zh.png; do
        if [[ -f "${startdir}/docs/${img}" ]]; then
            install -Dm644 "${startdir}/docs/${img}" "${pkgdir}/usr/share/doc/${pkgname}/docs/${img}"
        fi
    done
    install -Dm644 "${srcdir}/LICENSE" "${pkgdir}/usr/share/licenses/${pkgname}/LICENSE"
}
