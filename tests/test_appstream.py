"""Unit tests for the AppStream catalog generator."""

import argparse
import json
from unittest import mock

import pytest

from appstream import CorrelationEngine, FlathubComponent, FlathubFetcher, NixPackage, cmd_refresh


@pytest.mark.parametrize(
	("comp_type", "comp_id", "bundle", "expected"),
	[
		(
			"desktop-application",
			"org.gnome.Geary.desktop",
			"app/org.gnome.Geary/x86_64/stable",
			"org.gnome.Geary",
		),
		# ".desktop" is part of the real ID here
		(
			"desktop-application",
			"org.telegram.desktop",
			"app/org.telegram.desktop/x86_64/stable",
			"org.telegram.desktop",
		),
		# Legacy component type
		("desktop", "org.mozilla.firefox", "app/org.mozilla.firefox/x86_64/stable", "org.mozilla.firefox"),
	],
)
def test_parse_component_id(tmp_path, comp_type, comp_id, bundle, expected):
	"""Desktop apps are parsed with their real Flathub ID."""
	xml = tmp_path / "appstream.xml"
	xml.write_text(
		f'<components><component type="{comp_type}"><id>{comp_id}</id>'
		f'<bundle type="flatpak">{bundle}</bundle></component></components>'
	)
	components = FlathubFetcher(tmp_path).parse_appstream(xml)
	assert list(components) == [expected]
	assert 'type="desktop-application"' in components[expected].raw_xml


def test_refresh_filters_packages(tmp_path):
	"""Channel prefixes, module sets and broken packages are dropped."""
	packages = {
		"nixos.spotify": {"pname": "spotify"},
		"nixos.kdePackages.kate": {"pname": "kate"},
		"nixos.python312Packages.recoll": {"pname": "recoll"},
		"nixos.texlivePackages.chess": {"pname": "chess"},
		"nixos.natron": {"pname": "natron", "meta": {"broken": True}},
	}
	output = tmp_path / "apps.json"
	with mock.patch("subprocess.run", return_value=mock.MagicMock(stdout=json.dumps(packages))):
		cmd_refresh(argparse.Namespace(nixpkgs=None, output=str(output)))
	assert set(json.loads(output.read_text())["packages"]) == {"spotify", "kdePackages.kate"}


def test_correlate_id_ending_in_desktop():
	"""An ID ending in ".desktop" is matched by the name before it."""
	component = FlathubComponent(
		"com.jgraph.drawio.desktop",
		"draw.io",
		"",
		"",
		project_urls=["https://github.com/jgraph/drawio-desktop"],
	)
	mappings = CorrelationEngine().correlate(
		{component.id: component},
		{"drawio": NixPackage("drawio", "drawio", "1.0", homepage="https://github.com/jgraph/drawio")},
	)
	assert [(m.flathub_id, m.nixpkgs_attr) for m in mappings] == [("com.jgraph.drawio.desktop", "drawio")]


def _match(component, *packages, known=None):
	"""Correlate one app and return the matched attribute, if any."""
	engine = CorrelationEngine()
	for flathub_id, attr in (known or {}).items():
		engine.add_known_mapping(flathub_id, attr)
	mappings = engine.correlate({component.id: component}, {p.attr: p for p in packages})
	return mappings[0].nixpkgs_attr if mappings else None


@pytest.mark.parametrize(
	("flathub_id", "url", "homepage", "expected"),
	[
		# Same account, in the ID or a link
		("io.github.alainm23.planify", None, "https://github.com/alainm23/planify", "planify"),
		("io.github._0_don.planify", None, "https://github.com/0-don/planify", "planify"),
		("com.example.planify", "https://gitlab.com/me/planify", "https://me.gitlab.io/planify", "planify"),
		# Same website, in the ID or a link
		("org.mozilla.planify", None, "https://planify.mozilla.org", "planify"),
		("com.example.planify", "https://planify.app/", "https://www.planify.app", "planify"),
		# Sharing a code host is not sharing an owner
		("io.github.someone.planify", None, "https://github.com/alainm23/planify", None),
		("com.example.planify", "https://github.com/me/planify", "https://github.com/you/planify", None),
		("com.example.planify", None, "", None),
	],
)
def test_match_by_owner(flathub_id, url, homepage, expected):
	"""A name match needs the same owner when the descriptions say nothing."""
	component = FlathubComponent(flathub_id, "Planify", "", "", project_urls=[url] if url else [])
	assert _match(component, NixPackage("planify", "planify", "1.0", homepage=homepage)) == expected


def test_match_by_description():
	"""Without a common owner, the descriptions must be similar, ignoring the name."""
	component = FlathubComponent("org.example.Selene", "Selene", "Selene is a chat and file sharing app", "")
	assert _match(component, NixPackage("selene", "selene", "1", "Selene, a Lua linter")) is None
	assert _match(component, NixPackage("selene", "selene", "1", "Chat with file sharing")) == "selene"


def test_match_prefers_gnome_package():
	"""GNOME apps are usually packaged as gnome-<name>."""
	component = FlathubComponent("org.gnome.Boxes", "Boxes", "Virtualization made simple", "")
	boxes = NixPackage("boxes", "boxes", "1", homepage="https://boxes.thomasjensen.com")
	gnome_boxes = NixPackage("gnome-boxes", "gnome-boxes", "1", homepage="https://apps.gnome.org/Boxes/")
	assert _match(component, boxes, gnome_boxes) == "gnome-boxes"


def test_known_mapping_can_block():
	"""Mapping an app to null prevents a match."""
	component = FlathubComponent("org.example.app", "App", "", "")
	package = NixPackage("app", "app", "1", homepage="https://example.org")
	assert _match(component, package) == "app"
	assert _match(component, package, known={"org.example.app": None}) is None


def test_parse_uses_untranslated_text(tmp_path):
	"""Translations can come before the original text."""
	xml = tmp_path / "appstream.xml"
	xml.write_text(
		'<components><component type="desktop-application"><id>org.example.app</id>'
		'<summary xml:lang="de">Bildbetrachter</summary><summary>Image viewer</summary></component></components>'
	)
	assert FlathubFetcher(tmp_path).parse_appstream(xml)["org.example.app"].summary == "Image viewer"
