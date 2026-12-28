#
# spec file for package lostrego
#
# Copyright (c) 2026 Ignacio Serantes
# License: GPL-3.0-or-later
#

# Build only for the default Python flavor (avoid duplicate installs per Python version)
%define pythons python3

Name:           lostrego
Version:        0.2.0
Release:        1
Summary:        Graphical manager for LMDB databases
License:        GPL-3.0-or-later
URL:            https://github.com/serantes/lostrego
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

# --- PYTHON BUILD DEPENDENCIES (from pyproject.toml) ---
BuildRequires:  python-rpm-macros
BuildRequires:  python3-base >= 3.12
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools >= 77
BuildRequires:  python3-wheel

# --- TEST DEPENDENCIES ---
BuildRequires:  python3-lmdb >= 1.7.5
BuildRequires:  python3-pyside6 >= 6.6
BuildRequires:  python3-pytest >= 8
# mdb_load, with which a test checks the dumps
BuildRequires:  lmdb

# System and desktop integration utilities
BuildRequires:  fdupes
# Owns /usr/share/icons/hicolor/*/apps, where the icon goes
BuildRequires:  hicolor-icon-theme

# --- RUNTIME DEPENDENCIES (from pyproject.toml) ---
Requires:       python3-lmdb >= 1.7.5
Requires:       python3-pyside6 >= 6.6
Requires:       hicolor-icon-theme

%description
Lostrego is a graphical manager for LMDB databases, designed for databases
that other applications are using at the same time. It browses and edits
records, runs queries in a small SQL-like language, makes and restores
backups, and does maintenance.

%prep
%autosetup -p1

%build
%pyproject_wheel

%install
%pyproject_install

# The wheel does not carry the menu entry nor the icon of the theme
install -Dm644 data/lostrego.desktop \
    %{buildroot}%{_datadir}/applications/lostrego.desktop
install -Dm644 src/lostrego/assets/lostrego.svg \
    %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/lostrego.svg

# Remove duplicated files using hardlinks
%fdupes %{buildroot}%{python3_sitelib}

%check
# Test the installed copy, not the one in src
export PYTHONPATH=%{buildroot}%{python3_sitelib}
export PYTHONDONTWRITEBYTECODE=1
export QT_QPA_PLATFORM=offscreen
python3 -m pytest -p no:cacheprovider -o pythonpath=

%files
%license LICENSE
%doc README.md CHANGELOG.md
%{_bindir}/lostrego
%{python3_sitelib}/lostrego/
%{python3_sitelib}/lostrego-*-info/
%{_datadir}/applications/lostrego.desktop
%{_datadir}/icons/hicolor/scalable/apps/lostrego.svg

%changelog
* Mon Dec 28 2026 Ignacio Serantes <kde@aynoa.es> - 0.2.0
- Filter the Data tab by a text contained in the value.
- Show JSON values indented, read-only, in the record form.
- Show the fields of a row in a query result.
- List the last queries run, to use them again or remove them.

* Sun Dec 27 2026 Ignacio Serantes <kde@aynoa.es> - 0.1.0
- Initial release.
