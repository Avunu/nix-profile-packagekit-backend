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
	component = FlathubComponent("com.jgraph.drawio.desktop", "draw.io", "", "")
	mappings = CorrelationEngine().correlate(
		{component.id: component}, {"drawio": NixPackage("drawio", "drawio", "1.0")}
	)
	assert [(m.flathub_id, m.nixpkgs_attr) for m in mappings] == [("com.jgraph.drawio.desktop", "drawio")]
