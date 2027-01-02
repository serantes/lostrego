#
# spec file for package lostrego
#
# Copyright (c) 2026 Ignacio Serantes
# License: GPL-3.0-or-later
#

# Build only for the default Python flavor (avoid duplicate installs per Python version)
%define pythons python3

Name:           lostrego
Version:        0.4.0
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
* Sat Jan 02 2027 Ignacio Serantes <kde@aynoa.net> - 0.4.0
- Add plugins with formats for the data of other applications, and one for the
  index of Baloo.
- Warn before changing the type of the data, and if the values that a query
  uses have no fields.
- Reach and suggest the fields of a JSON value from its name in the queries.
- Show the results of a query in any format, and copy the condition that finds
  a value.
- Show a symbol for the characters that are not seen.
- Fix the texts cut in the settings window with a large font.
- Fix a crash on quitting, which also made the tests fail in the build service.

* Thu Dec 31 2026 Ignacio Serantes <kde@aynoa.net> - 0.3.0
- Extend the queries with joins by key, groups, functions, UPDATE, INSERT and
  EXPLAIN, and make them faster.
- Open several queries in tabs, save them, suggest names and show colors.
- Open the databases read-only by default.
- Import CSV and JSON files, and compare a database with a backup.
- Add more formats: signed and floating point numbers, dates, UUID,
  MessagePack and compressed values.
- Filter by keys of any format, and go to a key or to the last page.
- Cancel backups, dumps, checks and slow filters.
- Fix values changed by the record form, failed exports that destroyed the
  existing file, and writes lost if the data file was replaced.
- Fix a test that failed without fonts installed, as in the build service.

* Mon Dec 28 2026 Ignacio Serantes <kde@aynoa.net> - 0.2.0
- Filter the Data tab by a text contained in the value.
- Show JSON values indented, read-only, in the record form.
- Show the fields of a row in a query result.
- List the last queries run, to use them again or remove them.

* Sun Dec 27 2026 Ignacio Serantes <kde@aynoa.net> - 0.1.0
- Initial release.
