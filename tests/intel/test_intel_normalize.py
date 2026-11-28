import pytest

from intel import cpe
from intel.normalize import clean_version, load_aliases, name_matches, norm_name


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Microsoft Corporation", "microsoft"),
        ("Microsoft Corp.", "microsoft"),
        ("Astrana Health, Inc.  (ASTH)  (CIK 0001083446)", "astrana health"),
        ("The Vanguard Group, Inc. ", "vanguard group"),
        ("AT&T Inc.", "at and t"),
        ("Zürich Insurance", "zurich insurance"),
        ("", ""),
        (None, ""),
        (42, ""),
    ],
)
def test_norm_name(raw, expected):
    assert norm_name(raw) == expected


def test_matching_is_exact_not_substring():
    assert name_matches("Oracle Corporation", ["Oracle"])
    assert not name_matches("Oracle Credit Union", ["Oracle"])
    assert not name_matches("Google", ["Go"])
    assert not name_matches("", [""])


def test_group_is_not_a_legal_suffix():
    assert not name_matches("Vanguard Group, Inc.", ["Vanguard"])
    assert name_matches("Vanguard Group, Inc.", ["Vanguard", "Vanguard Group"])


def test_norm_name_caps_hostile_input():
    assert len(norm_name("a " * 100000)) < 700


def test_alias_table_canonical_vendor():
    a = load_aliases()
    assert a.canonical_vendor("Microsoft Corporation") == "microsoft"
    assert a.canonical_vendor("OpenBSD Project") == "openbsd"
    assert a.canonical_vendor("Some Unknown Publisher Ltd") == "some_unknown_publisher"


def test_alias_table_product_rules():
    a = load_aliases()
    rule = a.match_product("openssh-server")
    assert (rule.vendor, rule.product) == ("openbsd", "openssh")
    assert a.match_product("nginx-common").product == "nginx"
    assert a.match_product("totally-unknown-tool") is None


@pytest.mark.parametrize(
    "raw,expected",
    [("1:9.6p1-3ubuntu13.5", "9.6p1"), ("1.18.0-6ubuntu14", "1.18.0"), ("24.0.7", "24.0.7"), ("2.39.5+dfsg-1", "2.39.5"), (None, "")],
)
def test_clean_version(raw, expected):
    assert clean_version(raw) == expected


def test_cpe_helpers():
    c = cpe.make_cpe("OpenBSD", "OpenSSH", "9.1")
    assert c == "cpe:2.3:a:openbsd:openssh:9.1:*:*:*:*:*:*:*"
    assert cpe.is_cpe(c)
    assert not cpe.is_cpe("cpe:2.3:a:too:short")
    assert not cpe.is_cpe("not a cpe")
    wild = cpe.make_cpe("f5", "nginx")
    assert cpe.with_version(wild, "1.18.0") == "cpe:2.3:a:f5:nginx:1.18.0:*:*:*:*:*:*:*"
    # a CPE that already names a version (or '-' for OS release CPEs) is left alone
    os_cpe = "cpe:2.3:o:microsoft:windows_11_23h2:-:*:*:*:*:*:*:*"
    assert cpe.with_version(os_cpe, "10.0.22631") == os_cpe
    assert cpe.cpe_vendor_product(c) == ("openbsd", "openssh")
    assert cpe.match_string(c) == "cpe:2.3:a:openbsd:openssh"


def test_cpe_slug_strips_hostile_characters():
    assert cpe.slug("Evil: Product;rm -rf /") == "evil_productrm_-rf_"
