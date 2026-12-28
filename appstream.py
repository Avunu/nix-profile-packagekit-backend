#!/usr/bin/env python3
#
# Licensed under the GNU General Public License Version 2
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
#
# Copyright (C) 2025-2026 PackageKit Nix Backend Contributors

"""
AppStream metadata generator for nixpkgs using Flathub data correlation.

This module:
1. Loads prepackaged nixpkgs application metadata (from nixpkgs-apps.json)
2. Downloads AppStream metadata from Flathub
3. Correlates nixpkgs packages with Flathub components via intelligent matching
4. Generates merged AppStream catalog with nixpkgs versions but Flathub metadata

The nixpkgs-apps.json file should be regenerated periodically on a machine
with access to nixpkgs source. This avoids runtime dependency on nix-search
or package building.

Usage:
	python appstream.py generate --output ./appstream-data
	python appstream.py info firefox
	python appstream.py match org.videolan.VLC
	python appstream.py correlate --report ./correlation-report.json
	python appstream.py refresh --output ./nixpkgs-apps.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse

import tldextract

# Flathub AppStream data URLs
FLATHUB_APPSTREAM_URL = "https://dl.flathub.org/repo/appstream/x86_64/appstream.xml.gz"
FLATHUB_ICONS_BASE_URL = "https://dl.flathub.org/repo/appstream/x86_64/icons"

XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

# Default cache directory
DEFAULT_CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "nix-appstream"


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class NixPackage:
	"""Represents a nixpkgs package with metadata for correlation."""

	attr: str  # e.g., "firefox"
	pname: str  # e.g., "firefox"
	version: str
	description: str = ""
	homepage: str = ""
	license: str = ""


@dataclass
class FlathubComponent:
	"""Represents an AppStream component from Flathub."""

	id: str  # e.g., "org.mozilla.firefox"
	name: str
	summary: str
	description: str
	categories: list[str] = field(default_factory=list)
	keywords: list[str] = field(default_factory=list)
	screenshots: list[str] = field(default_factory=list)
	icon_url: str | None = None
	icon_cached: str | None = None
	homepage: str | None = None
	project_urls: list[str] = field(default_factory=list)  # homepage, source, bug tracker
	developer_name: str | None = None
	raw_xml: str = ""


@dataclass
class AppStreamMapping:
	"""Mapping between a Flathub component and nixpkgs package."""

	flathub_id: str
	nixpkgs_attr: str
	nixpkgs_version: str
	confidence: float = 1.0  # 1.0 = exact match, <1.0 = heuristic
	match_reason: str = ""  # Description of why this matched


# =============================================================================
# Nixpkgs Data Loader (prepackaged data)
# =============================================================================

# Default path for prepackaged nixpkgs data
DEFAULT_NIXPKGS_DATA = Path(__file__).parent / "nixpkgs-apps.json"


class NixpkgsLoader:
	"""
	Loads prepackaged nixpkgs application data.

	The data file should be generated periodically on a machine with
	access to nixpkgs source, using the companion script that queries
	package metadata directly.
	"""

	def __init__(self, data_file: Path = DEFAULT_NIXPKGS_DATA):
		"""
		Initialize the loader.

		Args:
			data_file: Path to prepackaged JSON data
		"""
		self.data_file = data_file
		self._packages: dict[str, NixPackage] = {}

	def load(self) -> dict[str, NixPackage]:
		"""
		Load packages from the prepackaged data file.

		Returns:
			Dict mapping package attr to NixPackage
		"""
		if self._packages:
			return self._packages

		if not self.data_file.exists():
			print(f"Warning: Nixpkgs data file not found: {self.data_file}", file=sys.stderr)
			print("Run 'nix-appstream refresh' on a machine with nixpkgs access", file=sys.stderr)
			return {}

		print(f"Loading nixpkgs data from {self.data_file}...")

		with open(self.data_file) as f:
			data = json.load(f)

		packages_data = data.get("packages", {})
		for attr, pkg_data in packages_data.items():
			if not attr:
				continue

			self._packages[attr] = NixPackage(
				attr=attr,
				pname=pkg_data.get("pname", attr),
				version=pkg_data.get("version", "unknown"),
				description=pkg_data.get("description", ""),
				homepage=pkg_data.get("homepage", ""),
				license=pkg_data.get("license", "unknown"),
			)

		print(f"Loaded {len(self._packages)} packages")
		return self._packages

	def get_package(self, attr: str) -> NixPackage | None:
		"""Get a specific package by attribute name."""
		if not self._packages:
			self.load()
		return self._packages.get(attr)


# =============================================================================
# Flathub AppStream Fetcher
# =============================================================================


class FlathubFetcher:
	"""Downloads and parses Flathub AppStream data."""

	def __init__(self, cache_dir: Path = DEFAULT_CACHE_DIR):
		"""
		Initialize the fetcher.

		Args:
			cache_dir: Directory for caching downloaded data
		"""
		self.cache_dir = cache_dir
		self.cache_dir.mkdir(parents=True, exist_ok=True)

	def fetch_appstream_data(self, max_age_hours: int = 24) -> Path:
		"""
		Download and cache Flathub AppStream data.

		Args:
			max_age_hours: Maximum cache age in hours before re-downloading

		Returns:
			Path to the decompressed XML file
		"""
		gz_path = self.cache_dir / "flathub-appstream.xml.gz"
		xml_path = self.cache_dir / "flathub-appstream.xml"

		# Check if we have a recent cache
		if xml_path.exists():
			import time

			age_hours = (time.time() - xml_path.stat().st_mtime) / 3600
			if age_hours < max_age_hours:
				print(f"Using cached Flathub data (age: {age_hours:.1f}h)")
				return xml_path

		print("Downloading Flathub AppStream data...")
		urllib.request.urlretrieve(FLATHUB_APPSTREAM_URL, gz_path)

		print("Decompressing...")
		with gzip.open(gz_path, "rb") as f_in:
			with open(xml_path, "wb") as f_out:
				f_out.write(f_in.read())

		return xml_path

	@staticmethod
	def _find_untranslated(component: ET.Element, tag: str) -> ET.Element | None:
		"""Find the untranslated (English) child element; translations may come first."""
		elements = component.findall(tag)
		return next((e for e in elements if not e.get(XML_LANG)), elements[0] if elements else None)

	def parse_appstream(self, xml_path: Path) -> dict[str, FlathubComponent]:
		"""
		Parse Flathub AppStream XML into components.

		Args:
			xml_path: Path to the AppStream XML file

		Returns:
			Dict mapping component ID (desktop ID) to FlathubComponent
		"""
		print(f"Parsing {xml_path}...")
		components: dict[str, FlathubComponent] = {}

		tree = ET.parse(xml_path)
		root = tree.getroot()

		for component in root.findall(".//component"):
			# Only process desktop applications ("desktop" is the legacy name for the type)
			if component.get("type") not in ("desktop-application", "desktop"):
				continue
			component.set("type", "desktop-application")

			# Get component ID
			id_elem = component.find("id")
			if id_elem is None or not id_elem.text:
				continue

			comp_id = id_elem.text
			# Normalize ID (remove .desktop suffix if present), unless the suffix is part
			# of the app's actual ID, as in the bundle "app/org.telegram.desktop/x86_64/stable"
			if f"/{comp_id}/" not in component.findtext("bundle", ""):
				comp_id = comp_id.removesuffix(".desktop")

			# Extract metadata
			name_elem = component.find("name")
			summary_elem = self._find_untranslated(component, "summary")
			desc_elem = self._find_untranslated(component, "description")

			# Get description text (may have nested <p> tags)
			description = ""
			if desc_elem is not None:
				desc_parts = []
				for p in desc_elem.findall("p"):
					if p.text and not p.get(XML_LANG):
						desc_parts.append(p.text)
				description = "\n\n".join(desc_parts)
				if not description and desc_elem.text:
					description = desc_elem.text

			# Get categories
			categories = []
			for cat in component.findall(".//category"):
				if cat.text:
					categories.append(cat.text)

			# Get keywords
			keywords = []
			for kw in component.findall(".//keyword"):
				if kw.text:
					keywords.append(kw.text)

			# Get screenshots
			screenshots = []
			for screenshot in component.findall(".//screenshot/image"):
				if screenshot.text and screenshot.get("type") == "source":
					screenshots.append(screenshot.text)

			# Get icon
			icon_url = None
			icon_cached = None
			for icon in component.findall("icon"):
				icon_type = icon.get("type", "")
				if icon_type == "remote" and icon.text:
					icon_url = icon.text
				elif icon_type == "cached" and icon.text:
					icon_cached = icon.text

			# Get homepage
			homepage = None
			for url in component.findall("url"):
				if url.get("type") == "homepage" and url.text:
					homepage = url.text
					break

			project_urls = [
				url.text
				for url in component.findall("url")
				if url.text and url.get("type") in ("homepage", "vcs-browser", "bugtracker")
			]

			# Get developer name
			developer_name = None
			dev_elem = component.find("developer_name")
			if dev_elem is not None and dev_elem.text:
				developer_name = dev_elem.text

			# Store raw XML for later transformation
			raw_xml = ET.tostring(component, encoding="unicode")

			components[comp_id] = FlathubComponent(
				id=comp_id,
				name=name_elem.text if name_elem is not None and name_elem.text else comp_id,
				summary=summary_elem.text if summary_elem is not None and summary_elem.text else "",
				description=description,
				categories=categories,
				keywords=keywords,
				screenshots=screenshots,
				icon_url=icon_url,
				icon_cached=icon_cached,
				homepage=homepage,
				project_urls=project_urls,
				developer_name=developer_name,
				raw_xml=raw_xml,
			)

		print(f"Parsed {len(components)} desktop applications from Flathub")
		return components

	def download_icon(
		self,
		component: FlathubComponent,
		output_dir: Path,
		sizes: list[str] | None = None,
	) -> dict[str, Path]:
		"""
		Download icons for a component.

		Args:
			component: FlathubComponent to download icons for
			output_dir: Base output directory for icons
			sizes: Icon sizes to download (default: ["64x64", "128x128"])

		Returns:
			Dict mapping size to downloaded icon path
		"""
		if sizes is None:
			sizes = ["64x64", "128x128"]

		downloaded = {}

		for size in sizes:
			icon_dir = output_dir / "icons" / size
			icon_dir.mkdir(parents=True, exist_ok=True)

			# Try cached icon first
			if component.icon_cached:
				icon_filename = component.icon_cached
				if not icon_filename.endswith((".png", ".svg")):
					icon_filename += ".png"

				icon_url = f"{FLATHUB_ICONS_BASE_URL}/{size}/{icon_filename}"
				icon_path = icon_dir / f"{component.id}.png"

				try:
					urllib.request.urlretrieve(icon_url, icon_path)
					downloaded[size] = icon_path
				except Exception:
					pass

			# Fall back to remote icon
			elif component.icon_url:
				ext = ".svg" if component.icon_url.endswith(".svg") else ".png"
				icon_path = icon_dir / f"{component.id}{ext}"

				try:
					urllib.request.urlretrieve(component.icon_url, icon_path)
					downloaded[size] = icon_path
				except Exception:
					pass

		return downloaded


# =============================================================================
# Correlation Engine - Intelligent Matching
# =============================================================================


class CorrelationEngine:
	"""
	Correlates nixpkgs packages with Flathub components.

	Unrelated projects often share a name, so a package whose pname or attribute
	matches the last part of the Flathub ID also needs one piece of evidence:
	1. Same owner: both link to the same website or code hosting account
	2. Similar description: both use at least MIN_SHARED_WORDS of the same words

	Known mappings override this, or block an app entirely when set to null.
	"""

	# Hosts shared by unrelated projects, where the owner is part of the path
	CODE_HOSTS: ClassVar[dict[str, str]] = {
		"bitbucket.org": "bitbucket",
		"codeberg.org": "codeberg",
		"git.sr.ht": "srht",
		"github.com": "github",
		"gitlab.com": "gitlab",
		"gitlab.freedesktop.org": "freedesktop",
		"launchpad.net": "launchpad",
		"sr.ht": "srht",
	}

	# Hosts shared by unrelated projects, where the owner is the subdomain
	PAGES_HOSTS: ClassVar[dict[str, str]] = {
		"codeberg.page": "codeberg",
		"github.io": "github",
		"gitlab.io": "gitlab",
		"itch.io": "itch",
		"sourceforge.io": "sourceforge",
		"sourceforge.net": "sourceforge",
	}

	# Flathub ID prefixes that are followed by an account name
	ID_HOSTS: ClassVar[dict[str, str]] = {
		"com.github": "github",
		"com.gitlab": "gitlab",
		"io.github": "github",
		"io.gitlab": "gitlab",
		"io.sourceforge": "sourceforge",
		"net.sourceforge": "sourceforge",
		"org.codeberg": "codeberg",
		"page.codeberg": "codeberg",
	}

	MIN_SHARED_WORDS = 2

	# Words that say little about what an application does
	STOP_WORDS = frozenset(
		"""
		and app application based client desktop for free from gnome gtk kde linux open
		program simple software source that the tool using with written you your
		""".split()
	)

	def __init__(self):
		"""Initialize the correlation engine."""
		self._known_mappings: dict[str, str | None] = {}  # flathub_id -> nixpkgs_attr, None to block

	def add_known_mapping(self, flathub_id: str, nixpkgs_attr: str | None):
		"""Add a known mapping between Flathub ID and nixpkgs attr."""
		self._known_mappings[flathub_id] = nixpkgs_attr

	def load_known_mappings(self, mappings_file: Path):
		"""Load known mappings from a JSON file."""
		if mappings_file.exists():
			with open(mappings_file) as f:
				data = json.load(f)
				# Filter out comment keys
				for k, v in data.items():
					if not k.startswith("_"):
						self._known_mappings[k] = v

	def correlate(
		self,
		flathub_components: dict[str, FlathubComponent],
		nixpkgs_packages: dict[str, NixPackage],
	) -> list[AppStreamMapping]:
		"""
		Correlate Flathub components with nixpkgs packages.

		Uses intelligent matching based on pname and homepage analysis.
		Known mappings are applied as overrides for cases where auto-matching fails.

		Args:
			flathub_components: Dict of flathub_id -> FlathubComponent
			nixpkgs_packages: Dict of attr -> NixPackage

		Returns:
			List of AppStreamMapping objects
		"""
		mappings: list[AppStreamMapping] = []
		matched_flathub_ids: set[str] = set()
		matched_nix_attrs: set[str] = set()

		# Index packages by the names an app could match, preferring pname matches
		packages_by_name: dict[str, list[tuple[NixPackage, str]]] = {}
		for pkg in nixpkgs_packages.values():
			packages_by_name.setdefault(pkg.pname.lower(), []).append((pkg, "pname"))
		for pkg in nixpkgs_packages.values():
			if pkg.attr.lower() != pkg.pname.lower():
				packages_by_name.setdefault(pkg.attr.lower(), []).append((pkg, "attr"))

		# Strategy 1: Automatic matching by name plus evidence
		for flathub_id, component in flathub_components.items():
			if self._known_mappings.get(flathub_id, "") is None:
				continue  # Blocked

			match = self._find_best_match(component, packages_by_name, matched_nix_attrs)

			if match:
				pkg, confidence, reason = match
				mappings.append(
					AppStreamMapping(
						flathub_id=flathub_id,
						nixpkgs_attr=pkg.attr,
						nixpkgs_version=pkg.version,
						confidence=confidence,
						match_reason=reason,
					)
				)
				matched_flathub_ids.add(flathub_id)
				matched_nix_attrs.add(pkg.attr)

		# Strategy 2: Apply known mappings as overrides
		# These fix incorrect auto-matches or add missing mappings
		for flathub_id, nixpkgs_attr in self._known_mappings.items():
			if (
				nixpkgs_attr is None
				or flathub_id not in flathub_components
				or nixpkgs_attr not in nixpkgs_packages
			):
				continue

			pkg = nixpkgs_packages[nixpkgs_attr]

			# Check if we already have a mapping for this flathub_id
			existing_idx = None
			for i, m in enumerate(mappings):
				if m.flathub_id == flathub_id:
					existing_idx = i
					break

			new_mapping = AppStreamMapping(
				flathub_id=flathub_id,
				nixpkgs_attr=nixpkgs_attr,
				nixpkgs_version=pkg.version,
				confidence=1.0,
				match_reason="override mapping",
			)

			if existing_idx is not None:
				# Replace existing mapping (override)
				old_attr = mappings[existing_idx].nixpkgs_attr
				if old_attr != nixpkgs_attr:
					matched_nix_attrs.discard(old_attr)
				mappings[existing_idx] = new_mapping
			else:
				# Add new mapping
				mappings.append(new_mapping)
				matched_flathub_ids.add(flathub_id)

			matched_nix_attrs.add(nixpkgs_attr)

		# Sort by confidence
		mappings.sort(key=lambda m: (-m.confidence, m.flathub_id))

		return mappings

	def _find_best_match(
		self,
		component: FlathubComponent,
		packages_by_name: dict[str, list[tuple[NixPackage, str]]],
		matched_attrs: set[str],
	) -> tuple[NixPackage, float, str] | None:
		"""
		Find the best matching nixpkgs package for a Flathub component.

		Returns:
			Tuple of (NixPackage, confidence, reason) or None
		"""
		# Some real IDs end in ".desktop" (com.jgraph.drawio.desktop); the name comes before it
		flathub_parts = component.id.lower().removesuffix(".desktop").split(".")
		if len(flathub_parts) < 2:
			return None

		names = [flathub_parts[-1]]
		if flathub_parts[:2] == ["org", "gnome"]:
			names.insert(0, f"gnome-{names[0]}")  # e.g. org.gnome.Boxes is gnome-boxes

		candidates: list[tuple[NixPackage, float, str]] = []
		owners = self._component_owners(component, flathub_parts)
		for name in names:
			for pkg, kind in packages_by_name.get(name, []):
				if pkg.attr in matched_attrs:
					continue
				if owners & self._url_owners(pkg.homepage):
					candidates.append(
						(pkg, 0.95 if kind == "pname" else 0.9, f"{kind} '{name}' + same owner")
					)
				elif self._shared_words(component, pkg) >= self.MIN_SHARED_WORDS:
					confidence = 0.7 if kind == "pname" else 0.6
					candidates.append((pkg, confidence, f"{kind} '{name}' + similar description"))

		return max(candidates, key=lambda c: c[1], default=None)

	def _component_owners(self, component: FlathubComponent, flathub_parts: list[str]) -> set[str]:
		"""Get who owns a Flathub app, from its links and its ID."""
		owners = self._url_owners(component.project_urls)
		host = self.ID_HOSTS.get(".".join(flathub_parts[:2]))
		if host is None:
			# IDs are reversed domains: org.mozilla.firefox belongs to mozilla.org
			owners.add(f"{flathub_parts[1]}.{flathub_parts[0]}".replace("_", "-"))
		elif len(flathub_parts) > 2:
			# IDs can't contain "-" or start with a digit: io.github._0_don is github.com/0-don
			owners.add(f"{host}:{flathub_parts[2].replace('_', '-').lstrip('-')}")
		return owners

	def _url_owners(self, urls: str | list[str] | None) -> set[str]:
		"""Get the owners of URLs: a domain, or "host:account" on shared hosts."""
		owners = set()
		for url in [urls] if isinstance(urls, str) else urls or []:
			try:
				parsed = urlparse(url.lower())
				host = (parsed.hostname or "").removeprefix("www.")
			except ValueError:
				continue
			path = [part for part in parsed.path.split("/") if part]
			ext = tldextract.extract(host)

			if host in self.CODE_HOSTS:
				if path:
					owners.add(f"{self.CODE_HOSTS[host]}:{path[0].lstrip('~').replace('_', '-')}")
			elif host == "sourceforge.net":
				if len(path) > 1:  # /projects/name or /p/name
					owners.add(f"sourceforge:{path[1]}")
			elif pages_host := next((h for h in self.PAGES_HOSTS if host.endswith(f".{h}")), None):
				account = host.removesuffix(f".{pages_host}").split(".")[-1]
				owners.add(f"{self.PAGES_HOSTS[pages_host]}:{account}")
			elif ext.domain and ext.suffix:
				owners.add(f"{ext.domain}.{ext.suffix}")
		return owners

	def _shared_words(self, component: FlathubComponent, pkg: NixPackage) -> int:
		"""Count the words both descriptions use, other than the application's name."""
		name = self._words(f"{component.name} {pkg.pname}")
		flathub_words = self._words(f"{component.summary} {component.description}")
		return len((flathub_words & self._words(pkg.description)) - name)

	def _words(self, text: str) -> set[str]:
		"""Split text into meaningful words, shortened so that e.g. "player" matches "players"."""
		words = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
		return {word[:6] for word in words if word not in self.STOP_WORDS}

	def _parse_flathub_id(self, flathub_id: str) -> dict:
		"""Parse a Flathub ID into its components."""
		parts = flathub_id.split(".")
		return {
			"full": flathub_id,
			"parts": parts,
			"name": parts[-1] if parts else "",
			"domain": ".".join(parts[:-1]) if len(parts) > 1 else "",
		}


# =============================================================================
# AppStream Catalog Generator
# =============================================================================


class AppStreamGenerator:
	"""Generates AppStream catalog from correlated data."""

	def __init__(self, output_dir: Path):
		"""
		Initialize the generator.

		Args:
			output_dir: Output directory for generated data
		"""
		self.output_dir = output_dir
		self.output_dir.mkdir(parents=True, exist_ok=True)

	def generate_catalog(
		self,
		mappings: list[AppStreamMapping],
		flathub_components: dict[str, FlathubComponent],
		nixpkgs_packages: dict[str, NixPackage],
		download_icons: bool = True,
		fetcher: FlathubFetcher | None = None,
	) -> Path:
		"""
		Generate AppStream catalog XML.

		Merges Flathub metadata with nixpkgs version/package info.

		Args:
			mappings: List of correlations
			flathub_components: Flathub component data
			nixpkgs_packages: Nixpkgs package data
			download_icons: Whether to download icons
			fetcher: FlathubFetcher for icon downloads

		Returns:
			Path to generated catalog
		"""
		print(f"Generating AppStream catalog with {len(mappings)} components...")

		# Create XML structure
		root = ET.Element("components")
		root.set("version", "0.16")
		root.set("origin", "nixpkgs")

		included: list[FlathubComponent] = []

		for mapping in mappings:
			component = flathub_components.get(mapping.flathub_id)
			if not component:
				continue

			# Get nixpkgs info if available
			nix_info = None
			for pkg in nixpkgs_packages.values():
				if pkg.attr == mapping.nixpkgs_attr:
					nix_info = pkg
					break

			# Transform component XML
			try:
				transformed = self._transform_component(component, mapping, nix_info)
				comp_elem = ET.fromstring(transformed)
				root.append(comp_elem)
				included.append(component)

			except ET.ParseError as e:
				print(f"Error parsing component {mapping.flathub_id}: {e}", file=sys.stderr)
				continue

		# Download icons
		icon_count = 0
		if download_icons and fetcher:
			with ThreadPoolExecutor(max_workers=8) as executor:
				results = executor.map(lambda c: fetcher.download_icon(c, self.output_dir), included)
				icon_count = sum(1 for icons in results if icons)

		# Write catalog
		xml_dir = self.output_dir / "swcatalog" / "xml"
		xml_dir.mkdir(parents=True, exist_ok=True)

		catalog_path = xml_dir / "nixpkgs.xml"
		tree = ET.ElementTree(root)
		ET.indent(tree, space="  ")
		tree.write(catalog_path, encoding="unicode", xml_declaration=True)

		# Compress
		with open(catalog_path, "rb") as f_in:
			with gzip.open(str(catalog_path) + ".gz", "wb") as f_out:
				f_out.write(f_in.read())

		print(f"Generated catalog: {catalog_path}.gz")
		print(f"Downloaded {icon_count} icons")

		# Move icons to standard location
		icons_src = self.output_dir / "icons"
		icons_dst = self.output_dir / "swcatalog" / "icons" / "nixpkgs"
		if icons_src.exists():
			icons_dst.parent.mkdir(parents=True, exist_ok=True)
			if icons_dst.exists():
				import shutil

				shutil.rmtree(icons_dst)
			icons_src.rename(icons_dst)

		return catalog_path

	def _transform_component(
		self,
		component: FlathubComponent,
		mapping: AppStreamMapping,
		nix_info: NixPackage | None,
	) -> str:
		"""
		Transform a Flathub component for nixpkgs.

		Changes:
		- Sets <pkgname> to nixpkgs attribute
		- Updates version to nixpkgs version
		- Updates icon paths to local
		"""
		elem = ET.fromstring(component.raw_xml)

		# Update or add pkgname (nixpkgs attribute)
		# Strip common prefixes like "nixos." that nix-env -qaP adds but aren't used
		# in actual package commands like "nix profile install nixpkgs#firefox"
		pkgname = elem.find("pkgname")
		if pkgname is None:
			pkgname = ET.SubElement(elem, "pkgname")
		pkg_attr = mapping.nixpkgs_attr
		# Remove nixos. prefix if present (from nix-env -qaP output)
		if pkg_attr.startswith("nixos."):
			pkg_attr = pkg_attr[6:]  # len("nixos.") = 6
		pkgname.text = pkg_attr

		# Don't include version/releases in AppStream data
		# Version should come from PackageKit backend dynamically:
		# - nix-search for available packages
		# - manifest.json for installed packages
		# Remove any existing releases section to keep metadata static
		releases = elem.find("releases")
		if releases is not None:
			elem.remove(releases)

		# Update icon to local path
		for icon in elem.findall("icon"):
			icon_type = icon.get("type", "")
			if icon_type == "cached" and icon.text:
				# Point to our local icons
				icon.set("type", "cached")
				icon.get("width", "128")
				icon.get("height", "128")
				icon.text = f"{component.id}.png"

		# Remove <bundle type="flatpak"> elements inherited from Flathub.
		# GNOME Software uses <bundle> to route components to plugins — if it
		# sees "flatpak" it bypasses PackageKit entirely. Removing it forces
		# GNOME Software to use <pkgname> correlation with the PackageKit backend.
		for bundle in elem.findall("bundle"):
			elem.remove(bundle)

		return ET.tostring(elem, encoding="unicode")

	def generate_report(
		self,
		mappings: list[AppStreamMapping],
		flathub_components: dict[str, FlathubComponent],
		output_path: Path | None = None,
	) -> dict:
		"""
		Generate a JSON report of the correlation results.

		Args:
			mappings: List of correlations
			flathub_components: Flathub components for stats
			output_path: Optional path to write report

		Returns:
			Report dictionary
		"""
		report = {
			"total_flathub_components": len(flathub_components),
			"total_mappings": len(mappings),
			"coverage_percent": (len(mappings) / len(flathub_components) * 100) if flathub_components else 0,
			"by_confidence": {
				"override": len([m for m in mappings if m.confidence == 1.0]),
				"high": len([m for m in mappings if 0.9 <= m.confidence < 1.0]),
				"medium": len([m for m in mappings if 0.6 <= m.confidence < 0.9]),
				"low": len([m for m in mappings if m.confidence < 0.6]),
			},
			"mappings": [
				{
					"flathub_id": m.flathub_id,
					"nixpkgs_attr": m.nixpkgs_attr,
					"version": m.nixpkgs_version,
					"confidence": m.confidence,
					"name": flathub_components.get(
						m.flathub_id, FlathubComponent(m.flathub_id, "", "", "")
					).name,
				}
				for m in mappings
			],
			"unmapped_popular": [
				{"id": comp.id, "name": comp.name}
				for comp_id, comp in list(flathub_components.items())[:200]
				if not any(m.flathub_id == comp_id for m in mappings)
			][:50],
		}

		if output_path:
			with open(output_path, "w") as f:
				json.dump(report, f, indent=2)
			print(f"Generated report: {output_path}")

		return report


# =============================================================================
# Main Workflow
# =============================================================================


def generate_appstream(
	output_dir: Path,
	cache_dir: Path = DEFAULT_CACHE_DIR,
	download_icons: bool = True,
	mappings_file: Path | None = None,
	nixpkgs_data: Path | None = None,
) -> Path:
	"""
	Main workflow to generate AppStream data.

	This uses intelligent correlation between prepackaged nixpkgs metadata
	and Flathub components - no package building required!

	Args:
		output_dir: Output directory for generated data
		cache_dir: Cache directory for downloads
		download_icons: Whether to download icons
		mappings_file: Optional JSON file with known flathub_id -> attr mappings
		nixpkgs_data: Path to prepackaged nixpkgs JSON data

	Returns:
		Path to generated catalog
	"""
	# Initialize components
	loader = NixpkgsLoader(nixpkgs_data) if nixpkgs_data else NixpkgsLoader()
	fetcher = FlathubFetcher(cache_dir)
	correlator = CorrelationEngine()
	generator = AppStreamGenerator(output_dir)

	# Load known mappings if provided
	if mappings_file:
		correlator.load_known_mappings(mappings_file)

	# Fetch Flathub data
	print("=" * 60)
	print("Step 1: Fetching Flathub AppStream data")
	print("=" * 60)
	xml_path = fetcher.fetch_appstream_data()
	flathub_components = fetcher.parse_appstream(xml_path)

	# Load prepackaged nixpkgs metadata
	print()
	print("=" * 60)
	print("Step 2: Loading nixpkgs metadata")
	print("=" * 60)
	nixpkgs_packages = loader.load()

	# Correlate using intelligent matching
	print()
	print("=" * 60)
	print("Step 3: Correlating packages (name + owner or description)")
	print("=" * 60)
	mappings = correlator.correlate(flathub_components, nixpkgs_packages)
	print(f"Created {len(mappings)} mappings")

	# Show some stats
	high_conf = len([m for m in mappings if m.confidence >= 0.9])
	med_conf = len([m for m in mappings if 0.7 <= m.confidence < 0.9])
	low_conf = len([m for m in mappings if m.confidence < 0.7])
	print(f"  - High confidence (≥0.9): {high_conf}")
	print(f"  - Medium confidence (0.7-0.9): {med_conf}")
	print(f"  - Low confidence (<0.7): {low_conf}")

	# Generate catalog
	print()
	print("=" * 60)
	print("Step 4: Generating AppStream catalog")
	print("=" * 60)
	catalog_path = generator.generate_catalog(
		mappings,
		flathub_components,
		nixpkgs_packages,
		download_icons=download_icons,
		fetcher=fetcher,
	)

	# Generate report
	report_path = output_dir / "correlation-report.json"
	report = generator.generate_report(mappings, flathub_components, report_path)
	print(f"Coverage: {report['coverage_percent']:.1f}%")

	return catalog_path


# =============================================================================
# CLI Entry Points
# =============================================================================


def cmd_generate(args):
	"""Generate AppStream data."""
	mappings_file = Path(args.mappings) if args.mappings and Path(args.mappings).exists() else None
	nixpkgs_data = Path(args.nixpkgs_data) if args.nixpkgs_data else None

	generate_appstream(
		output_dir=Path(args.output),
		cache_dir=Path(args.cache_dir),
		download_icons=not args.no_icons,
		mappings_file=mappings_file,
		nixpkgs_data=nixpkgs_data,
	)


def cmd_info(args):
	"""Show info about a nixpkgs package."""
	nixpkgs_data = Path(args.nixpkgs_data) if args.nixpkgs_data else None
	loader = NixpkgsLoader(nixpkgs_data) if nixpkgs_data else NixpkgsLoader()

	print(f"Looking up {args.package}...")
	pkg = loader.get_package(args.package)

	if pkg:
		print(f"\nPackage: {pkg.attr}")
		print(f"  pname: {pkg.pname}")
		print(f"  version: {pkg.version}")
		print(f"  homepage: {pkg.homepage}")
		print(f"  license: {pkg.license}")
		print(
			f"  description: {pkg.description[:200]}..."
			if len(pkg.description) > 200
			else f"  description: {pkg.description}"
		)
	else:
		print(f"Package '{args.package}' not found")


def cmd_match(args):
	"""Test correlation for a specific Flathub ID."""
	cache_dir = Path(args.cache_dir)
	nixpkgs_data = Path(args.nixpkgs_data) if args.nixpkgs_data else None
	loader = NixpkgsLoader(nixpkgs_data) if nixpkgs_data else NixpkgsLoader()
	fetcher = FlathubFetcher(cache_dir)
	correlator = CorrelationEngine()

	if args.mappings and Path(args.mappings).exists():
		correlator.load_known_mappings(Path(args.mappings))

	# Fetch Flathub data
	print("Fetching Flathub data...")
	xml_path = fetcher.fetch_appstream_data()
	flathub_components = fetcher.parse_appstream(xml_path)

	if args.flathub_id not in flathub_components:
		print(f"Flathub ID '{args.flathub_id}' not found")
		return

	component = flathub_components[args.flathub_id]
	print(f"\nFlathub component: {args.flathub_id}")
	print(f"  Name: {component.name}")
	print(f"  Summary: {component.summary}")

	# Load nixpkgs packages
	print("\nLoading nixpkgs data...")
	nixpkgs_packages = loader.load()

	# Try to correlate just this one
	mappings = correlator.correlate({args.flathub_id: component}, nixpkgs_packages)

	if mappings:
		m = mappings[0]
		print("\n✓ Match found!")
		print(f"  nixpkgs attr: {m.nixpkgs_attr}")
		print(f"  version: {m.nixpkgs_version}")
		print(f"  confidence: {m.confidence:.2f}")
		print(f"  reason: {m.match_reason}")

		# Show the nixpkgs package details
		if m.nixpkgs_attr in nixpkgs_packages:
			pkg = nixpkgs_packages[m.nixpkgs_attr]
			print(f"\n  nixpkgs homepage: {pkg.homepage}")
	else:
		print("\n✗ No match found")

		# Show what we tried to match
		flathub_parts = args.flathub_id.lower().removesuffix(".desktop").split(".")
		print(f"\n  Flathub ID parts: {flathub_parts}")
		print(f"  Looking for pname: {flathub_parts[-1]}")


def cmd_correlate(args):
	"""Run correlation and generate report only."""
	cache_dir = Path(args.cache_dir)
	nixpkgs_data = Path(args.nixpkgs_data) if args.nixpkgs_data else None
	loader = NixpkgsLoader(nixpkgs_data) if nixpkgs_data else NixpkgsLoader()
	fetcher = FlathubFetcher(cache_dir)
	correlator = CorrelationEngine()

	if args.mappings and Path(args.mappings).exists():
		correlator.load_known_mappings(Path(args.mappings))

	# Fetch and parse Flathub
	print("Fetching Flathub data...")
	xml_path = fetcher.fetch_appstream_data()
	flathub_components = fetcher.parse_appstream(xml_path)

	# Load nixpkgs
	print("Loading nixpkgs data...")
	nixpkgs_packages = loader.load()

	# Run correlation
	print("Running correlation...")
	mappings = correlator.correlate(flathub_components, nixpkgs_packages)

	# Generate report
	output_path = Path(args.report)
	generator = AppStreamGenerator(output_path.parent)
	report = generator.generate_report(mappings, flathub_components, output_path)

	print(f"\nCoverage: {report['coverage_percent']:.1f}%")
	print(f"Report written to: {output_path}")


# Nested package sets that contain applications. Others (python3Packages, texlivePackages,
# gnomeExtensions, ...) hold modules whose names often collide with unrelated applications.
APPLICATION_SETS = frozenset(
	{"CuboCore", "cinnamon", "gnome", "jetbrains", "kdePackages", "libsForQt5", "mate", "pantheon", "xfce"}
)


def cmd_refresh(args):
	"""Refresh nixpkgs-apps.json by querying local nixpkgs."""
	print("Querying local nixpkgs for package metadata...")
	print("This may take a minute or two...")

	# Use nix-env to query all packages with JSON output
	# This gives us: name, pname, version, description, meta.homepage, meta.license
	nixpkgs_arg = []
	if hasattr(args, "nixpkgs") and args.nixpkgs:
		nixpkgs_arg = ["-f", args.nixpkgs]

	try:
		result = subprocess.run(
			["nix-env", *nixpkgs_arg, "-qaP", "--json", "--meta"],
			capture_output=True,
			text=True,
			check=True,
		)
	except subprocess.CalledProcessError as e:
		print(f"Error querying nixpkgs: {e.stderr}")
		sys.exit(1)
	except FileNotFoundError:
		print("Error: nix-env not found. Make sure Nix is installed.")
		sys.exit(1)

	raw_packages = json.loads(result.stdout)
	if not nixpkgs_arg:
		# Without -f, nix-env prefixes attributes with the channel name (e.g. "nixos.firefox"),
		# which would defeat the filters below and the known mappings
		raw_packages = {
			attr.removeprefix("nixos.").removeprefix("nixpkgs."): data for attr, data in raw_packages.items()
		}
	print(f"Found {len(raw_packages)} total packages")

	# Filter to likely GUI applications
	# Heuristics: has a homepage, not a library (doesn't start with lib),
	# not a font, not a -unwrapped variant, etc.
	packages = {}
	skipped = {"no_pname": 0, "library": 0, "font": 0, "unwrapped": 0, "module": 0, "broken": 0}

	for attr, data in raw_packages.items():
		meta = data.get("meta", {})
		pname = data.get("pname", "")

		# Skip packages without pname
		if not pname:
			skipped["no_pname"] += 1
			continue

		# Skip obvious non-applications
		pname_lower = pname.lower()
		if pname_lower.startswith("lib") and not pname_lower.startswith("libre"):
			skipped["library"] += 1
			continue
		if "font" in pname_lower or pname_lower.endswith("-fonts"):
			skipped["font"] += 1
			continue
		if pname_lower.endswith("-unwrapped"):
			skipped["unwrapped"] += 1
			continue
		if "." in attr and attr.split(".", 1)[0] not in APPLICATION_SETS:
			skipped["module"] += 1
			continue
		if meta.get("broken") or meta.get("unsupported"):
			skipped["broken"] += 1
			continue

		# Extract license info
		license_info = meta.get("license", {})
		if isinstance(license_info, list):
			license_names = [
				lic.get("shortName", lic.get("spdxId", "unknown")) if isinstance(lic, dict) else str(lic)
				for lic in license_info
			]
			license_str = " AND ".join(license_names)
		elif isinstance(license_info, dict):
			license_str = license_info.get("shortName", license_info.get("spdxId", "unknown"))
		else:
			license_str = str(license_info) if license_info else None

		packages[attr] = {
			"attr": attr,
			"pname": pname,
			"version": data.get("version", ""),
			"description": meta.get("description", ""),
			"homepage": meta.get("homepage", ""),
			"license": license_str,
		}

	print(f"Filtered to {len(packages)} candidate applications")
	print(f"Skipped: {skipped}")

	# Build output structure
	output = {
		"_meta": {
			"generated": datetime.now(UTC).isoformat(),
			"source": args.nixpkgs if hasattr(args, "nixpkgs") and args.nixpkgs else "default nixpkgs",
			"total_packages": len(raw_packages),
			"filtered_packages": len(packages),
		},
		"packages": packages,
	}

	# Write output
	output_path = Path(args.output)
	output_path.parent.mkdir(parents=True, exist_ok=True)
	with open(output_path, "w") as f:
		json.dump(output, f, indent=2)

	print(f"\nWrote {len(packages)} packages to {output_path}")
	print(f"Total nixpkgs queried: {len(raw_packages)}")


def main():
	"""CLI entry point."""
	parser = argparse.ArgumentParser(
		description="Generate AppStream metadata for nixpkgs using Flathub correlation"
	)
	subparsers = parser.add_subparsers(dest="command", help="Available commands")

	# Common arguments
	def add_common_args(p):
		p.add_argument(
			"--nixpkgs-data",
			default=str(DEFAULT_NIXPKGS_DATA),
			help="Path to prepackaged nixpkgs JSON data",
		)

	# Generate command
	gen_parser = subparsers.add_parser("generate", help="Generate AppStream catalog")
	gen_parser.add_argument(
		"-o",
		"--output",
		default="./appstream-data",
		help="Output directory",
	)
	gen_parser.add_argument(
		"--cache-dir",
		default=str(DEFAULT_CACHE_DIR),
		help="Cache directory for downloads",
	)
	gen_parser.add_argument(
		"--no-icons",
		action="store_true",
		help="Skip downloading icons",
	)
	gen_parser.add_argument(
		"--mappings",
		default="known-mappings.json",
		help="JSON file with known flathub_id -> nixpkgs attr mappings",
	)
	add_common_args(gen_parser)
	gen_parser.set_defaults(func=cmd_generate)

	# Info command - show info about a nixpkgs package
	info_parser = subparsers.add_parser("info", help="Show info about a nixpkgs package")
	info_parser.add_argument("package", help="Package attribute to look up")
	add_common_args(info_parser)
	info_parser.set_defaults(func=cmd_info)

	# Match command - test correlation for a specific Flathub ID
	match_parser = subparsers.add_parser("match", help="Test correlation for a Flathub ID")
	match_parser.add_argument("flathub_id", help="Flathub ID to match (e.g., org.mozilla.firefox)")
	match_parser.add_argument(
		"--cache-dir",
		default=str(DEFAULT_CACHE_DIR),
		help="Cache directory for downloads",
	)
	match_parser.add_argument(
		"--mappings",
		default="known-mappings.json",
		help="JSON file with known flathub_id -> nixpkgs attr mappings",
	)
	add_common_args(match_parser)
	match_parser.set_defaults(func=cmd_match)

	# Correlate command - run full correlation and generate report
	corr_parser = subparsers.add_parser("correlate", help="Run correlation and generate report")
	corr_parser.add_argument(
		"-r",
		"--report",
		default="./correlation-report.json",
		help="Output report path",
	)
	corr_parser.add_argument(
		"--cache-dir",
		default=str(DEFAULT_CACHE_DIR),
		help="Cache directory for downloads",
	)
	corr_parser.add_argument(
		"--mappings",
		default="known-mappings.json",
		help="JSON file with known flathub_id -> nixpkgs attr mappings",
	)
	add_common_args(corr_parser)
	corr_parser.set_defaults(func=cmd_correlate)

	# Refresh command - regenerate nixpkgs-apps.json from local nixpkgs
	refresh_parser = subparsers.add_parser(
		"refresh", help="Refresh nixpkgs-apps.json by querying local nixpkgs"
	)
	refresh_parser.add_argument(
		"-o",
		"--output",
		default="./nixpkgs-apps.json",
		help="Output path for nixpkgs data JSON",
	)
	refresh_parser.add_argument(
		"--nixpkgs",
		help="Path to nixpkgs (optional, uses default if not specified)",
	)
	refresh_parser.set_defaults(func=cmd_refresh)

	args = parser.parse_args()

	if args.command is None:
		parser.print_help()
		sys.exit(1)

	args.func(args)


if __name__ == "__main__":
	main()
