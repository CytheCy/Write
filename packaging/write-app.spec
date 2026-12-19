Name:           write-app
Version:        1.0.7
Release:        1%{?dist}
Summary:        Native Markdown and plain text notepad
# No license has been declared by the project; do not assume an open-source license.
License:        LicenseRef-Not-Specified
URL:            https://github.com/CytheCy/Write
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  python3-pyside6 >= 6.6
BuildRequires:  python3-pyspellchecker >= 0.8.4
BuildRequires:  desktop-file-utils
Requires:       python3
Requires:       python3.12
Requires:       espeak-ng
Requires:       libsndfile
Requires:       python3-rpm
Requires:       dnf5
Requires:       polkit
Requires:       python3-pyside6 >= 6.6
Requires:       python3-pyspellchecker >= 0.8.4
Requires:       python3-pyspellchecker < 1

%description
Write is a native Qt notepad for Markdown and plain text, with source highlighting,
offline English spell checking, a heading panel, and configurable themes.

%prep
%autosetup

%build
# Python sources need no compilation step.

%install
install -d %{buildroot}%{_datadir}/%{name} %{buildroot}%{_bindir}
install -m 644 main.py viewport_layout.py ai_requests.py markup.py app_settings.py project_colors.py project_tree_model.py project_search.py settings_ui.py themes.py spelling.py references.py reference_api.py reference_widgets.py updater.py update_helper.py VERSION write.svg WRITE-RPM-KEY.asc %{buildroot}%{_datadir}/%{name}/
install -d %{buildroot}%{_datadir}/%{name}/kokoro_tts
install -m 644 kokoro_tts/*.py kokoro_tts/runtime-requirements.txt %{buildroot}%{_datadir}/%{name}/kokoro_tts/
install -d %{buildroot}%{_datadir}/%{name}/boxicons
install -m 644 boxicons/*.svg boxicons/LICENSE %{buildroot}%{_datadir}/%{name}/boxicons/
cat > %{buildroot}%{_bindir}/write-app <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/share/write-app/main.py "$@"
EOF
chmod 755 %{buildroot}%{_bindir}/write-app
install -Dm644 write.desktop %{buildroot}%{_datadir}/applications/write.desktop
install -Dm644 write.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/write.svg

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/write.desktop
cmp write.svg %{buildroot}%{_datadir}/%{name}/write.svg
cmp write.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/write.svg
QT_QPA_PLATFORM=offscreen %{__python3} - <<'PY'
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtSvg import QSvgRenderer

app = QGuiApplication([])
icon = 'write.svg'
assert QSvgRenderer(icon).isValid(), 'App icon SVG is invalid'
for size in (16, 22, 32, 48, 64, 128, 256, 512):
    assert not QIcon(icon).pixmap(size, size).isNull(), f'App icon cannot render at {size}px'
PY
QT_QPA_PLATFORM=offscreen %{__python3} -m unittest discover -s tests -v

%files
%doc README.md CHANGELOG.md
%{_bindir}/write-app
%{_datadir}/%{name}/
%{_datadir}/applications/write.desktop
%{_datadir}/icons/hicolor/scalable/apps/write.svg

%changelog
* Tue Nov 17 2026 Cy Porter <portercy@gmail.com> - 1.0.7-1
- Bundle the typewriter-key W icon for the app, update installer, and desktop launcher.
- Establish Write application, desktop, package, settings, and release identity.
- Add heading panel hover controls and delayed edge-triggered auto-hide.
- Add a document path hover card and combine whitespace cleanup actions.
- Support scrolling past the last line and preserve paragraph spacing.

* Thu Nov 12 2026 Cy Porter <portercy@gmail.com> - 1.0.6-1
- Restore exact window position, size, and maximized state, using XWayland when available.
- Handle pixel scroll events while editing Markdown.
- Detect unsaved changes by comparing source text with the last saved text.

* Wed Nov 11 2026 Cy Porter <portercy@gmail.com> - 1.0.5-1
- Advance the updater to DNF after release-key authorization completes.

* Wed Nov 11 2026 Cy Porter <portercy@gmail.com> - 1.0.4-1
- Publish checksum filenames the installed updater can match.
- Accept checksum filenames from older releases in the updater.

* Wed Nov 11 2026 Cy Porter <portercy@gmail.com> - 1.0.3-1
- Update the app icon and verify it in generated RPMs.
- Improve file dialogs, last-file restoration, themes, and editor behavior.

* Fri Nov 06 2026 Cy Porter <portercy@gmail.com> - 1.0.2-1
- Fix the Fedora release build for the signed updater.

* Fri Nov 06 2026 Cy Porter <portercy@gmail.com> - 1.0.1-1
- Add signed, user-initiated DNF updates.

* Wed Nov 04 2026 Cy Porter <portercy@gmail.com> - 1.0.0-1
- Initial RPM release.
