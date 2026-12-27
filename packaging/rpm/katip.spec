# Keep PyInstaller's appended CArchive intact and avoid debuginfo/rpath failures on bundled wheels.
%global debug_package %{nil}
%global __strip /bin/true
%global __brp_strip %{nil}
%global __brp_strip_comment_note %{nil}
%global __brp_strip_lto %{nil}
%global __brp_check_rpaths %{nil}

Name:           katip
Version:        %{_version}
Release:        1%{?dist}
Summary:        Ultra-fast AI voice dictation desktop assistant

License:        MIT
URL:            https://github.com/fat1h-ozturk/Katip
AutoReqProv:    no

%description
High-performance, low-latency cross-platform dictation assistant for Linux, Windows, and macOS.
Self-contained desktop application with system tray, global shortcut capture, and multi-model AI speech-to-text.

%install
mkdir -p %{buildroot}%{_bindir}
mkdir -p %{buildroot}/usr/lib/katip
mkdir -p %{buildroot}%{_datadir}/applications
mkdir -p %{buildroot}%{_datadir}/icons/hicolor/scalable/apps
mkdir -p %{buildroot}%{_datadir}/icons/hicolor/256x256/apps

cp -a %{_sourcedir}/dist/Katip/. %{buildroot}/usr/lib/katip/
chmod 755 %{buildroot}/usr/lib/katip/Katip
ln -sfn /usr/lib/katip/Katip %{buildroot}%{_bindir}/katip
install -m 644 %{_sourcedir}/katip.desktop %{buildroot}%{_datadir}/applications/katip.desktop
install -m 644 %{_sourcedir}/assets/katip.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/katip.svg
install -m 644 %{_sourcedir}/assets/katip-256.png %{buildroot}%{_datadir}/icons/hicolor/256x256/apps/katip.png

%files
%{_bindir}/katip
/usr/lib/katip
%{_datadir}/applications/katip.desktop
%{_datadir}/icons/hicolor/scalable/apps/katip.svg
%{_datadir}/icons/hicolor/256x256/apps/katip.png

%changelog
* Fri Oct 02 2026 Fatih Ozturk <fatih@example.com> - %{_version}-1
- Official RPM release for Fedora Linux
